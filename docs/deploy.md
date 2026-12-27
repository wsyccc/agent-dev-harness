# Run it: from a labelled issue to a pull request

What you get: you put the label `agent:ready` on a GitHub issue. An agent works on it in its own git
work tree, the branch is pushed through the repository's hooks, a pull request is opened, review
comments are answered, and you are told when a person is needed. **Merging is always yours**; there is
no code here that merges.

Want to try it without GitHub first? [examples/quickstart](../examples/quickstart/README.md) runs the
same service against a local repository, a ticket file and a local list of pull requests.

## 1. What it needs

- macOS or Linux, Python 3.10+, `git`.
- [Claude Code](https://code.claude.com) (`claude`), logged in as the user the service runs as.
- [GitHub CLI](https://cli.github.com) (`gh`), logged in. Best with an account of its own that has
  write access to the repository: then its comments and yours cannot be mixed up. If it has to be your
  own account, set `HARNESS_CODEHOST_SHARED_LOGIN=1`.
- A clone of the repository, used by nobody else. The service adds work trees to it.

## 2. What the agent may do

Decide this first. The agent runs commands **as the user of the service**: it can read what that user
can read and use what that user is logged in to. The service takes `GH_TOKEN` and friends out of its
environment (`HARNESS_AGENT_ENV_DROP`), but that is not a sandbox. Give the service its own user, or its
own virtual machine, with nothing on it that the agent must not see.

A headless agent has nobody to ask for permission, so `HARNESS_DISPATCH_CLAUDE_ARGS` has to say what is
allowed:

- `--permission-mode auto` — Claude Code judges each action itself. This is what the service was tried
  with; the mode has to be available to your account.
- `--permission-mode acceptEdits --allowedTools …` — your own list. It has to cover `git add`, `git
  commit`, your test commands, and `env` (the agent reports with
  `env PYTHONPATH=… python -m harness dispatch done …`).
- `--dangerously-skip-permissions` — only on a throwaway machine.

Who can start an agent, and with which words:

- Only people who may set labels on the repository (GitHub: triage permission and up).
- An issue whose title or text was edited after the label was set is not started: you approved other
  words than the ones that are there now.
- Comments on issues and pull requests reach the agent only when their author is owner, member or
  collaborator, or is listed in `HARNESS_TRUSTED_LOGINS` (review bots). Everybody else's are ignored.
- What agents write is masked before it is published (known secret shapes, home paths, your private
  terms). The commits themselves are checked by the hooks of *your* repository, so give it some;
  `harness/leakguard` can be one of them.

## 3. Set it up

```bash
git clone https://github.com/wsyccc/agent-dev-harness && cd agent-dev-harness
git clone https://github.com/OWNER/REPO /srv/agents/REPO
git -C /srv/agents/REPO config user.name  "my-bot"
git -C /srv/agents/REPO config user.email "my-bot@example.com"
```

Install the repository's git hooks in that clone too, if they need a step: pushes run them.

`.env` in the harness checkout (every key with its explanation: `.env.example`):

```
HARNESS_SERVICE_REPO=OWNER/REPO
HARNESS_SERVICE_CHECKOUT=/srv/agents/REPO
HARNESS_TRACKER=github
HARNESS_CODEHOST=github
HARNESS_CODEHOST_LOGIN=my-bot
HARNESS_DISPATCH_CLAUDE_ARGS=--permission-mode auto
HARNESS_NOTIFIER=webhook
HARNESS_NOTIFY_WEBHOOK_URL=https://chat.example.com/hooks/REPLACE_ME
```

```bash
chmod 600 .env
python3 -m harness service setup      # creates the four agent:* labels
python3 -m harness service doctor     # every line must be ok; each FAIL says what to do
python3 -m harness service once       # one tick, in the foreground
```

## 4. Keep it running

Linux:

```bash
mkdir -p ~/.config/systemd/user
python3 -m harness service unit systemd > ~/.config/systemd/user/agent-dev-harness.service
systemctl --user daemon-reload && systemctl --user enable --now agent-dev-harness
loginctl enable-linger "$USER"        # keep it running when you log out
journalctl --user -u agent-dev-harness -f
```

macOS:

```bash
mkdir -p ~/.cache/agent-dev-harness/service
python3 -m harness service unit launchd > ~/Library/LaunchAgents/agent-dev-harness.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/agent-dev-harness.plist
tail -f ~/.cache/agent-dev-harness/service/service.log
```

The unit contains the `PATH` of the shell you generated it in, so that `claude`, `gh` and your build
tools are found. Generate it again when that changes.

## 5. Day to day

| You | It |
| --- | --- |
| add `agent:ready` to an issue | takes it (label `agent:working`), at most `HARNESS_SERVICE_SLOTS` at a time |
| write `Depends on: #12` in an issue | waits until #12 is closed, then starts from the updated base branch |
| review the pull request | waits until you stop writing for one tick, fixes or answers everything in one go |
| merge | closes the issue and removes the work tree (a tree with uncommitted files is kept) |
| close the pull request | stops; `agent:ready` starts again from scratch |
| see `agent:needs-human` | read its question, answer in a comment, set `agent:ready`: the same session goes on |

`python3 -m harness service status` lists the tickets, `… dispatch status` the agent jobs.
For scripts, `… service status --json` prints a JSON array with one object per ticket: `number`, `phase`,
`title`, `job`, `pr` (all strings; `pr` is empty when there is none). Without tickets it is `[]`.
To stop one agent: `… dispatch stop --id <job>`.

Updating: `git pull` in the harness checkout, then restart the service. Running agents are not touched.

## 6. When something is wrong

| You see | It means |
| --- | --- |
| "Ticket N is stuck" | the same step failed five times (network, credentials); it keeps trying, the reason is in the message |
| "The service cannot work" | the tracker cannot be reached |
| `another service already uses …` (exit 3) | one service per `HARNESS_SERVICE_DIR`; a second repository needs its own `.env` (`HARNESS_ENV_FILE`) with other directories |
| a job ends as `blocked` with "no session transcript" | `HARNESS_CLAUDE_CONFIG_DIR` is not the directory Claude Code writes to |

A job's directory (`HARNESS_DISPATCH_DIR/<job>`) holds everything: `task.md`, `events.jsonl`,
`driver.log`, `outcome.json`, the raw output of each turn.
