# pipeline — pods, dispatch, feature pipeline, review, model calls

The README's "Architecture" and "Lifecycle of one ticket" sections are the overview; each module's
docstring records the incident it came from, its invariant and its failure direction. This doc is
the map and the rules that span modules.

## Modules

| Module | Decision (pure) | Side effects |
| --- | --- | --- |
| `pods/scheduler.py` | `plan(tickets, idle)` | `run_once(queue, FleetIO)` |
| `pods/occupancy.py` | `decide(state, probe)` | the caller's launcher |
| `pods/proctree.py` | `plan(table, roots, self_pid)` (tree + led process groups, never the own lineage) | `kill_tree` (TERM, grace `HARNESS_KILL_GRACE_S`, re-scan, KILL), `python -m harness killtree` |
| `pods/orphans.py` | `judge` (leftover of a dead test run -> stop; orphaned agent -> report) | `python -m harness orphans [--stop]`, stops through `proctree` |
| `dispatch/agents.py` | `last_json_block` (agent turn contract) | `ClaudeCodeRunner.spawn` (`HARNESS_CLAUDE_BIN`, `HARNESS_AGENT_TIMEOUT_S`) |
| `dispatch/session.py` | `state_of_lines` (transcript -> active / ended / limited / transient / auth / fatal / empty) | tail reader (grows until it holds a usable record), `find_session_file` (`HARNESS_CLAUDE_CONFIG_DIR`) |
| `dispatch/busy.py` | `judge` (does another process run this session: id, work tree, fresh transcript) | `ps` / `/proc` / `lsof` probes |
| `dispatch/watchdog.py` | `decide` (one tick's action), `core.ratelimit.next_wait_s` | `Watchdog` loop over an injected `WatchIO` |
| `dispatch/jobs.py` | `verdict` (done = clean, on the branch, commits) | `python -m harness dispatch …`: worktree, driver, markers, outcome (`HARNESS_DISPATCH_*`, `HARNESS_WATCH_*`) |
| `dispatch/feature/orchestrator.py` | `decide(state)` | — |
| `dispatch/feature/executor.py` | — | `Executor.step` (spawn A/B, commit + push via `SubprocessGit`) |
| `dispatch/feature/schema.py` / `state.py` | status strings, loop bounds | `feature_state.json` through `statestore` |
| `review/reviewloop.py` | `is_clean`, `pr_number` | `ReviewLoop.tick` through a `CodeHost` |
| `review/arbiter.py` | — | one arbiter turn, binding verdict |
| `review/codehost.py` | the `CodeHost` seam, `parse_ts` | implementations are plugins (`plugins/codehost/github.py`) |
| `models/chain.py` | `classify_exit`, budget reservation | `run_chain` (cooldowns file, JSONL receipts; `HARNESS_MODEL_COOLDOWN_S`) |
| `models/structured.py` | `problems` (does the answer have the shape), `find_object` | `ask_structured` through `run_chain`, one re-ask within one budget |

## Stopping processes (`pods/proctree.py`)

Stopping a process means stopping its tree **and** the process groups it leads: killing by parent
pid reaches only direct children, and forked workers re-parented to init keep running (and
holding memory, locks, ports). The set comes from one snapshot (`plan`); the caller's own lineage
is never touched; KILL goes only to processes that are still the same ones (same group, not
younger than first seen). A process table that cannot be read is "cannot tell" (exit 3), never
"all gone". It does not judge ownership — that is a gate's job, with the session transcript.
Known limit: process ages come from `ps` `etime` (one-second resolution), so a pid recycled within
the same second as a target that was seen at age 0 still passes the "same process" check for KILL.

## Leftover processes (`pods/orphans.py`)

Evidence, not age or name, decides: a process may be stopped only when its working directory is the test
tree of a pre-push whose pid is certainly gone, and it is an old enough orphan without a terminal. Orphaned
agent sessions are only reported. Whatever cannot be read is left alone, and every target is judged again
on a fresh process table right before it is stopped.

## Rules that span modules

- **Agents produce, code decides.** No agent turn decides whether to proceed; the orchestrator and
  scheduler do, from state files.
- **The executor commits and pushes, agents do not.** `SubprocessGit.commit_push` has no path that
  skips hooks; a hook rejection is fed back to the implementing agent verbatim, bounded by
  `MAX_IMPL_PUSH_ATTEMPTS`.
- **Rate limits are not failures** anywhere in the pipeline: not counted toward failure bounds, not
  a review round; the watermark only moves when feedback was really handled.
- **Every wait is bounded** (`schema.MAX_*`) and ends in `needs_human`. Nothing merges.

## Unattended dispatch (`dispatch/jobs.py`, `watchdog.py`)

One task = one git worktree on its own branch (`<HARNESS_DISPATCH_BRANCH_PREFIX>/<id>`), one headless
session with a pre-assigned id, one detached driver (`driver.lock`: one per job). The session can
only *claim* an end (`dispatch done` / `block` write markers); the watchdog keeps it going until a
marker exists, and the driver verifies a `done` (clean tree, still on the branch, commits beyond the
base; up to two repair rounds, then `unverified`; a worktree whose state cannot be read is
`unverified` without repair rounds). Nothing is pushed or merged. Each turn runs in its own process
group; a turn that outlives `HARNESS_AGENT_TIMEOUT_S` is stopped with its whole tree (`proctree`),
so its tests and git commands do not keep writing into the work tree. A first turn that could not
start or timed out without leaving a transcript ends `blocked` at once. A driver that crashes still
writes `outcome.json` (`crashed`, traceback tail) and runs the notify command. `dispatch resume` is
refused while a driver holds the job (it would only start a second driver that exits); `dispatch
stop` takes effect at the next tick, after a turn that is already running.

Watchdog rules (table in the module docstring): never resume a session another process runs (or
when that cannot be told — bounded, then blocked); a usage limit sleeps until the structured reset
time (+buffer, floor, 6 h ceiling, backoff when the announced reset already passed) and does not
count as a round; transient errors back off; auth / fatal errors block; an ended turn without the
finish command is nudged (quickly when it was the watchdog's own turn — the driver's first turn
counts as its own); waits are wall-clock chunks cut short by a marker or by someone resuming by
hand; `HARNESS_WATCH_MAX_ROUNDS` and three no-progress resumes in a row end in `blocked`. Every kind
of waiting is bounded in time and ends in `blocked` (which is what reaches a person): another
process running the session (`HARNESS_WATCH_MAX_BUSY_S`), no transcript or an empty one
(`HARNESS_WATCH_NO_TRANSCRIPT_S` — also what a wrong `HARNESS_CLAUDE_CONFIG_DIR` looks like), usage
limits that keep coming back with no real work in between (`HARNESS_WATCH_MAX_LIMITED_S` of time
actually slept; a resumed turn of ten minutes or more, or a resume by hand, resets the count).
Notification is a seam: `HARNESS_DISPATCH_NOTIFY_CMD` gets the outcome file.

A note for the session (`resume --note`, a repair) is repeated until a turn really ran. The driver stores
its own last turn in `job.json`, so the next driver of the job does not take it for somebody else's.

## Answers as data (`models/structured.py`)

`ask_structured(prompt, engines, shape, …)` wraps `run_chain`: an answer without the required keys moves
on to the next engine; wrong types or values go back once with the reasons; no answer at all is not
re-asked. The result has a value only when it passed. Read-only engines only: a rejected answer means the
prompt runs again.

## Planned here

Account switching on a usage limit (a runner plugin on top of an external account-pool package),
pod lifecycle tools, adversarial change review and mutation probes, model routing. They arrive in
later migration steps, each with tests, configuration keys and plugins as described in `core.md`.

## Pitfalls

- [transcript-tail-can-miss-the-last-record.md](../pitfalls/pipeline/transcript-tail-can-miss-the-last-record.md)
- [A successor must know its predecessor's last write](../pitfalls/pipeline/a-successor-must-know-its-predecessors-last-write.md)
