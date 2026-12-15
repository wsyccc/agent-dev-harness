# gates — command gates, read gate, hook wrappers

Gates are pure verdicts over what an agent is about to do; hooks are the thin IO that feeds them a
Claude Code `PreToolUse` payload (stdin JSON; exit 0 = allow, exit 2 + stderr = deny).

## 1. `gates/gatebypass.py` — never skip a git hook

Families (details and the reasoning in the module docstring):

1. `--no-verify` (and its abbreviations, `--no-verif`) on a sub-command that runs hooks (push,
   commit, merge, rebase, am — or any word that is not a known hook-free built-in, since it may be
   an alias), `git commit -n` including bundled flags (`-nm`); not `git push -n` (`--dry-run`).
   `git send-pack` pushes without hooks and always counts;
2. hook-disabling env vars on a push / commit (`HUSKY=0`, `SKIP=…`, `LEFTHOOK=0` …, also via
   `export`; an unknowable value like `HUSKY=$X` counts as disabling);
3. per-invocation hooks-path redirection (`-c core.hooksPath=…`, `--config-env`,
   `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_<n>`);
4. **persistent** redirection: `git config [set] core.hooksPath <dir>` where `<dir>` is not one of
   `allowed_hooks_paths` (default `githooks`); `--unset` / `unset` of the key; removing or renaming
   the `[core]` section; setting `include.path` / `includeIf.<cond>.path` (an included file can set
   the hooks path). Reading (`--get`, `get`, `--list`, or the bare key) is allowed —
   `devtools/setup-dev` and humans check it.

Family 3 also covers `include.path` / `includeIf.<cond>.path` in all four per-invocation spellings.
Assignments reach a later push / commit through `export`, `declare -x` / `typeset -x` and a bare
`X=…;` statement; `sh|bash|zsh -c '…'` and `eval …` are judged on their inner command. In family 4,
`get` / `list` are reads only as the sub-command (`git config core.hooksPath get` sets a path).

Aliases are judged by what they expand to: `git config alias.p '<value>'` and
`git -c alias.p=<value> …` are a bypass when `git <value>` (or the shell command of a `!` alias) is
one; `--config-env=alias.…` is not knowable and counts.

Callers can extend family 2 per repo (`extra_envs`): this repo's bash gate treats setting the leak
gate's own configuration (`HARNESS_LEAK_DENYLIST`, `HARNESS_PRIVATE_DIR`, `HARNESS_ENV_FILE`), and
`GIT_CONFIG_GLOBAL` / `GIT_CONFIG_SYSTEM` / `GIT_GRAFT_FILE`, inline on a commit / push as
disabling it.

Reserved words that open a command (`if`, `then`, `do`, `while`, `!`, `{` …) are peeled before
judging (`shellsplit.KEYWORDS`), and `sh|bash|zsh` with bundled flags (`-lc`, `-ec`) is a `-c` call
(`gatebypass.shell_c_commands`). Every word that is neither an option nor the value of an option
known to take one (`-o pipefail`, `-O extglob`, `--rcfile F`, also `-eo pipefail`) is judged as a
command: an option the gate does not know (`zsh --emulate sh -c '…'`) costs one harmless extra word
instead of hiding the command, and the positional words after the command string are judged too
(a false positive blocks). A word that cannot be lexed (an option value such as `"'"`) is skipped;
only when no word lexes does the call fail open. A script that uses its positional parameters
(`"$@"`, `$*`, `$0` … `$9`) is also judged with the following words substituted
(`gatebypass.expand_positional`; a quoted `"$*"` becomes one word, `$@` / `$*` otherwise one word per
argument): `bash -c 'git push "$@"' _ --no-verify` is a push without hooks,
`bash -c 'echo "$1"' _ -n` stays an `echo`.

Wrappers that run the rest of the line (`shellsplit.WRAPPER_VALUE_OPTS`: `env` — also `env -S
'…'`, `-S'…'`, `-iS '…'` — `command`, `exec`, `nohup`, `time`, `nice`, `sudo`, `doas`, `timeout` /
`gtimeout`, `stdbuf`, `ionice`, `caffeinate`, `xargs`) are peeled with their options, including the
options that take a value the way getopt reads them — the first such letter of a bundle takes the
rest of the word, or the next word when it is the last letter (`nice -n 5`, `timeout -k10s 600`,
`sudo -iu dev`, `sudo -uroot`, `xargs -0I {}`, `env -uHUSKY`) — and `timeout`'s duration, so
`timeout 600 git push …` is judged as the push.

`python -m harness push …` passes its arguments to `git push`, so it is judged like `git push …`
(`gatebypass.harness_push_args`, also `-mharness`, `-m harness.__main__`, interpreter options and
short-flag bundles before the module such as `-Bm`, `-Esm`, `-W default`: `--no-verify`, hook-disabling env, hooks-path redirection), and its exit code may not be piped
away (`pipeverdict`: `rc_only`). The command itself also refuses `--no-verify` and an environment
that disables hooks (`push-gates.md` §7).

Lexing failure -> allow with a trace (a gate that deadlocks innocent commits is worse); a positive
verdict always blocks; there is no escape hatch.

## 2. `gates/pipeverdict.py` — exit codes that cannot be swallowed

Three families keyed on where the verdict lives (`rc_only`, `tail_verdict`, `gates_next`); see the
module docstring for the table and the allowed idioms (`| grep -q`, `| tee file`, `pipefail`).

## 3. `gates/shellsplit.py`

The conservative lexer both gates (and the read gate) share. Here-docs raise `LexError` (callers
fail open); `$( … )` / back-tick substitutions and `case` are not understood (see Known limits);
`{ …; }` groups and reserved words are peeled by `split_prefix`.

## 4. `gates/readgate.py` — read before you write

Generic logic; the repo supplies `wanted(rel) -> [docs]`. A Bash reader counts only when its
output is neither piped onward nor redirected (`cat f | head`, `cat f > /dev/null` are not reads;
`cat f 2>/dev/null` is). Relative paths follow `cd` / `pushd` inside the command (an unknowable
destination makes them unresolvable). What counts as a read, the subagent
transcript rule, the "only real tool calls" rule and the nested-worktree rule are in the module
docstring. This repo wires it in `devtools/hooks/read_gate.py` with `devtools/lib/kb.py`
(see `dev-gates.md`).

Operational note: a Read issued in the **same parallel batch** of tool calls as the Write it is
meant to unlock may not be in the transcript yet when the Write's hook runs. Read first, wait for
the result, then write.

## 5. Hook wrappers (`harness/hooks/`)

`block_gate_bypass.py`, `require_pipe_verdict.py`, `block_shared_tree.py` (PreToolUse Bash) and
`require_foreground_wait.py` (Stop) are standalone hooks for any repo (wiring example:
`harness/hooks/settings.example.json`). This repo's own wiring is the combined
`devtools/hooks/bash_gate.py` (bypass + pipe verdict + shared tree) and the Stop hook.

## 6. `gates/sharedtree.py` — do not take other agents' work

Several agents may share one checkout. Blocked: `git stash` that creates a stash (bare, `push`,
`save` — also with paths: it is still a stash), and sweeping staging: `git add -A|--all|-u|--update|
--renormalize` (long options also as the unique prefixes git accepts: `--al`, `--upd`), `git add .`
/ `:/` / `*`, `git commit -a|--all` (also bundled `-am`; `-ma` is a message "a") and `git commit .`
/ `git commit -- :/` (option values such as `-m .` are skipped, never read as a pathspec).
Allowed: `git stash list|show` (read), `pop|apply` (recovery — never block the recovery path),
`drop|clear|create|store|branch`; `git add <paths>`; anything after `--` is a path. The verdict is
per git sub-command (`gatebypass.git_subcommand`), never a token set: `git log --grep stash` and
`echo git stash` are not stashes. Scope = wherever the hook is installed (shared checkouts).

## 7. `gates/stopgate.py` — a headless turn does not end with work in flight

Claude Code `Stop` payloads carry `background_tasks` (live tasks only). When
`CLAUDE_CODE_ENTRYPOINT` is headless (`sdk-cli`) and a task is not in a terminal status, the hook
blocks the stop (`{"decision": "block", "reason": …}`) and names every task id: the process exits
with the turn and kills them. Interactive sessions are allowed (a person decides); a payload without
the list is allowed with a warning ("cannot tell" is not "none"); `stop_hook_active` does not exempt
(Claude Code caps consecutive Stop blocks itself). Register on `Stop`, not `SubagentStop`.

The `background_tasks` field is not part of Claude Code's documented hook input; its shape was taken
from observed payloads, and the tests use constructed payloads. If a Claude Code version stops
sending it, the gate degrades to allow-with-warning — after upgrading Claude Code, end a headless
turn with a background task running once and check that the stop is blocked (Known limits).

## Known limits

The gates stop a well-meaning agent that takes a wrong turn; they are not a sandbox against a
hostile one (the git hooks and CI are the backstop). Open, by design or not yet worth the
complexity:

- **commands hidden in arguments**: `find … -exec git commit -n …`, `git submodule foreach '…'`,
  `parallel`, `watch`, `flock`, `chronic`, `uv run` and other runners not in the wrapper list; the
  gate judges the command word,
  not commands another program runs (`xargs` and the common wrappers are peeled, §1);
- **shell functions and substitutions**: `f() { git push --no-verify; }; f`, `git push $(echo …)`,
  back-ticks, here-docs (the lexer raises and the gate fails open), aliases or functions defined
  in a shell profile;
- **read gate, failed reads**: a `Read` call counts when it is issued, not when it succeeds — the
  gate reads tool calls only (tool results also carry the deny message, see §4), so a read of a
  file that errored still unlocks writes;
- the bash gate refuses the leak gate's configuration set inline on a commit / push; a value
  exported earlier in the same shell is honoured (that is where the real value lives);
- **shared work tree, discarding commands**: `sharedtree` blocks what *moves* other agents' work
  (stash, sweeping staging); commands that *discard* it — `git checkout -- .`, `git restore .`,
  `git reset --hard`, `git clean -f` — are not covered;
- **Stop gate payload**: it relies on an undocumented `background_tasks` field (§7); without it the
  gate cannot see background work and only warns;
- **arguments reached indirectly in a `-c` script**: the positional words are substituted only where
  the script names them (`"$@"`, `$1`); a loop (`for a in "$@"`), `shift`, `${@:2}` or a copy into a
  variable (`f=$1`) is not followed;
- **wrapper options outside the table**: an option a wrapper takes a value for but that is not in
  `shellsplit.WRAPPER_VALUE_OPTS` (e.g. `env -P dir`, `sudo -R dir`) and abbreviated long options
  (`timeout --kill 5 …`, `env --split '…'`) are read as flags, so their value is taken for the
  command.

## Pitfalls

(none yet)
