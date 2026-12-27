# Changelog

## Unreleased

## 0.2.0

**The harness runs end to end.** Label a GitHub issue `agent:ready` and get a pull request; start with
`docs/deploy.md`, or try it on a toy repository with `examples/quickstart`. Not tried yet: running
permanently under systemd or launchd, and notifications to a real chat tool.

Layout and safety groundwork for publishing more of the harness. **Breaking for importers**: module
paths changed, and a few behaviours changed with them (listed below: configuration-driven defaults,
a required code-host login, a renamed environment key, path-glob semantics for `cheap_globs`, the
git hooks no longer honouring `PYTHON=` / a caller's `PYTHONPATH`, a malformed pre-push ref list
blocking, stricter `__version__` parsing for release tags).

- **Layout**: `harness/core/` (statestore, atomicio, flockwait, ratelimit, cardid, tracker seam,
  new config / plugins / pathglob), `harness/dispatch/` (agents + `feature/` pipeline),
  `harness/review/` (review loop, arbiter, CodeHost seam), `harness/models/` (was `runner/`),
  `harness/prepush/starvation.py` (was top level), `harness/plugins/` (`tracker/local_json`,
  `codehost/github` — `GitHubCLI` moved out of the seam module), reserved `knowledge/` and
  `board/`, `examples/quickstart/`, `commands/`.
  Callers update imports, e.g. `harness.cardid` -> `harness.core.cardid`,
  `harness.feature.executor` -> `harness.dispatch.feature.executor`,
  `harness.feature.reviewloop` -> `harness.review.reviewloop`,
  `harness.feature.codehost.GitHubCLI` -> `harness.plugins.codehost.github.GitHubCLI`,
  `harness.runner.chain` -> `harness.models.chain`,
  `harness.tracker.local_json` -> `harness.plugins.tracker.local_json`.
- **Configuration**: `harness.core.config` registry; `.env.example` generated from it.
  `HARNESS_STATE_LOCK_TIMEOUT` is now `HARNESS_STATE_LOCK_TIMEOUT_S`. `ClaudeCodeRunner()` defaults
  come from `HARNESS_CLAUDE_BIN` / `HARNESS_AGENT_TIMEOUT_S`; `GitHubCLI` now requires a login.
- **Plugins**: `harness.core.plugins` resolves `HARNESS_TRACKER` / `HARNESS_CODEHOST` (built-in name
  or `module:attr`).
- **`pipeverdict.RC_ONLY_NAMES`** is empty by default (deployments add their own wrapper scripts).
- **Leak gate**: `harness.leakguard` — built-in shapes + private denylist (outside the repo), on
  pre-commit, commit-msg and pre-push (full pushed tree + every new commit, judged as `git push`
  sends them: no replace objects, no grafts, no per-invocation config, plumbing reads), CI with
  gitleaks. A missing denylist blocks commits and pushes: create it from
  `examples/private/leak-denylist.txt`. `.harness/leakscan.json` holds literal `allow` values.
- **Git hooks** run the harness next to them in an isolated interpreter (the checkout's `.venv`,
  else `python3`, with `-I`): no `PYTHON=` override (the `PYTHON` configuration key is gone), no
  caller `PYTHONPATH`, no `harness/` package from the repository being committed. `pre-push` is
  POSIX `/bin/sh`. Test commands come from `.harness/prepush.json` as committed in the pushed
  commit, and run without the repository-locating `GIT_*` variables git exports to hooks (from a
  linked worktree they made the tests' own `git` calls act on the pushed repository).
- **`cheap_globs`** in `.harness/prepush.json` are path globs now (`*` stays inside one directory,
  `**` spans directories); the defaults are `docs/**` and `**/*.md`.
- **Release tags** checked on push (`vX.Y.Z` = the one plain `__version__` line, changelog heading,
  on `main` at the push URL).
- **Gates**: `git config core.hooksPath <other>` / `--unset`, removing the `[core]` section and
  setting `include.path` (persistently or per invocation) are hook bypasses; assignments reach a
  later push through `export` / `declare -x` / bare `X=…;`; `sh -c` / `eval` are judged on their
  inner command; aliases are judged by their expansion; abbreviated `--no-verify`, bundled
  `commit -n`, `git send-pack` and merge / rebase / am count. The repo's bash gate refuses the leak
  gate's own configuration (and `GIT_CONFIG_GLOBAL` / `GIT_CONFIG_SYSTEM` / `GIT_GRAFT_FILE`)
  inline on a commit or push. New generic read gate `harness.gates.readgate` (piped / redirected readers do not
  count; relative paths follow `cd`).
- **Leak gate rules are vendor-neutral**: the built-in chat-tool id / tenant-domain shapes (and one
  vendor's bot-webhook path) are gone — a public rule naming a vendor tells everyone which tools a
  deployment uses. **Callers who relied on them add those shapes to their private denylist as
  `re:` entries** (template: `examples/private/leak-denylist.txt`). The `chat-id` category is gone.
- **CI** pins the gitleaks action by SHA (the object id of its `v2` tag, commit `ff98106e`, v2.3.9).
- **Gates** also see commands behind reserved words (`if …; then git push --no-verify`,
  `{ …; }`, `!`), `sh|bash|zsh` with bundled flags and value-taking options (`bash -lc '…'`,
  `bash -o pipefail -c '…'`; every non-option word of a `-c` call is judged, so an unknown option
  cannot hide the command; a script that uses `"$@"` / `$1` is judged with its arguments
  substituted), peel the common wrappers with their option values (`timeout 600 …`, `gtimeout`,
  `nice -n 5 …`, `sudo -iu …`, `doas`, `xargs …`, `env -S …`), read both forms of
  `GIT_CONFIG_PARAMETERS` (an allowed hooks path matches with or without a trailing `/`),
  and judge `python -m harness push …` (any spelling, also `-Bm`) like `git push …`.
- **Leak gate**: one more single-vendor URL shape (a push-notification service) moved from the
  built-in webhook rule to the private denylist; Slack / Discord webhook shapes stay built in.
- **Fixes**: a built-in plugin name with surrounding spaces is constructed like the built-in
  (it resolved to it but was called like a third-party factory); a release tag is refused when a
  later statement changes `__version__` (`+=`, annotations).
- **New gates**: `harness.gates.sharedtree` + hook `block_shared_tree.py` (no `git stash`, `git add
  -A` / `.` / `--renormalize` (also abbreviated), `git commit -a` / `git commit .` in a work tree
  other agents share; this repo's bash gate includes it) and
  `harness.gates.stopgate` + Stop hook `require_foreground_wait.py` (a headless session cannot end
  its turn while its background tasks run). New registered key `CLAUDE_CODE_ENTRYPOINT` (set by
  Claude Code; configuration names may now be `HARNESS_*` or a listed foreign name).
- **Push gates**: push holds (`python -m harness hold …`; the pre-push gate refuses a push that
  carries a held commit — also after amend / rebase / cherry-pick, matched by patch id; a hold on a
  vanished commit can be released by its sha; a range too large to judge blocks), `python -m harness
  push` (holds checked, then the full suite before git connects, then push; refuses `--no-verify` and
  a hook-disabling environment; failures classified as remote
  hang-up / ref race / other), `python -m harness branch-check`
  (`HARNESS_PROTECTED_BRANCHES`), and reaping of test worktrees a killed pre-push left behind
  (the throwaway worktree is now `<tmp>/prepush-<pid>-…/tree`).
- **Pods**: `harness.pods.proctree` + `python -m harness killtree` — stop a process tree and the
  process groups it leads (TERM, grace `HARNESS_KILL_GRACE_S`, re-scan for new forks, KILL), never
  the caller's own lineage.
- **Unattended dispatch**: `python -m harness dispatch start|done|block|status|stop|resume|run` —
  one task in its own worktree and branch, a headless Claude Code session, a watchdog
  (`harness.dispatch.watchdog`) that resumes it after usage limits / transient errors / silent ends
  and never while another process runs it (`dispatch.busy`), transcript states in
  `dispatch.session`, verification of `done` with repair rounds. Every wait is time-bounded and ends
  in `blocked`; a timed-out turn is stopped with its process tree; a crashed driver still writes an
  outcome and notifies. New keys `HARNESS_DISPATCH_*`, `HARNESS_WATCH_*` (including
  `_NO_TRANSCRIPT_S`, `_MAX_BUSY_S`, `_MAX_LIMITED_S`), `HARNESS_CLAUDE_CONFIG_DIR`;
  `core.ratelimit.next_wait_s` (wait ladder).
- **Fixes (watchdog)**: a transcript whose last record is bigger than the tail that is read
  (512 KiB) no longer reads as "no transcript" (the job ended `blocked` after
  `HARNESS_WATCH_NO_TRANSCRIPT_S` with a wrong reason); records containing U+2028 / U+2029 / U+0085
  are no longer cut in two and skipped. `dispatch.session.read_tail_with` is new.
- **Landed check**: `python -m harness landed [<rev>…]` — is this work on the remote branch, also when a
  rebase gave it another id? A failed fetch is "cannot tell" (exit 2), never "yes".
- **Checked JSON answers**: `harness.models.structured.ask_structured` — a shape in plain Python, one
  re-ask with the reasons, and a clear failure instead of half an answer.
- **Leftover processes**: `python -m harness orphans [--stop]` — processes of dead pre-push test runs
  (may be stopped) and orphaned agent sessions (only reported).
- **Duplicate check**: `harness.knowledge.dedup.file_issue` — agents that report the same problem again
  add to the open issue instead of creating a copy.
- **Split classifier**: `python -m harness split-classify` (first-match rules, leak-hit counts,
  reproducible table).
- **Dev contract**: `AGENTS.md`, `REVIEW_GUIDE.md`, `docs/` knowledge base, `devtools/setup-dev`,
  `devtools/hooks/{run,read_gate.py,bash_gate.py}`, `devtools/kb`, `.claude/settings.json`,
  `pyproject.toml`.
- **Service** (`harness.service`, `python -m harness service …`): the harness runs end to end — ready
  tickets, agents in their own work trees, verified commits pushed through the hooks, pull requests, review
  answers, questions to people, clean-up after the merge. `service doctor` checks a setup, `service unit`
  prints systemd / launchd files. Guide: `docs/deploy.md`. New commands `ticket` and `pr`.
- **`service status --json`**: a JSON array for scripts, one object per ticket with `number`, `phase`, `title`,
  `job`, `pr` (all strings; `[]` without tickets). Without `--json`, an empty status now says `no tickets yet`.
- **Plugins**: tracker `github` (GitHub Issues, status = label), code host `local`, notifiers `log`,
  `command`, `webhook`. `GitHubCLI` opens pull requests (it cannot merge) and **now ignores comments of
  people outside the project**; list review bots in `HARNESS_TRUSTED_LOGINS`.
- **Dispatch**: agents no longer inherit the variables in `HARNESS_AGENT_ENV_DROP` (GitHub tokens, the
  webhook URL) nor the harness's `PYTHONPATH`. A resumed job starts at once instead of waiting for its own
  transcript to age, and a note for the session is repeated until a turn really ran.
- **Leak gate**: a push that creates a branch is judged on the commits the destination does not have yet
  (it is asked at push time) instead of the whole history; the full tree is still judged. When the
  destination cannot be asked, the whole history is judged as before.

## 0.1.0

Initial public snapshot.
