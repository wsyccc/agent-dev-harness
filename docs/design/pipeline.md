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
| `dispatch/agents.py` | `last_json_block` (agent turn contract) | `ClaudeCodeRunner.spawn` (`HARNESS_CLAUDE_BIN`, `HARNESS_AGENT_TIMEOUT_S`) |
| `dispatch/feature/orchestrator.py` | `decide(state)` | — |
| `dispatch/feature/executor.py` | — | `Executor.step` (spawn A/B, commit + push via `SubprocessGit`) |
| `dispatch/feature/schema.py` / `state.py` | status strings, loop bounds | `feature_state.json` through `statestore` |
| `review/reviewloop.py` | `is_clean`, `pr_number` | `ReviewLoop.tick` through a `CodeHost` |
| `review/arbiter.py` | — | one arbiter turn, binding verdict |
| `review/codehost.py` | the `CodeHost` seam, `parse_ts` | implementations are plugins (`plugins/codehost/github.py`) |
| `models/chain.py` | `classify_exit`, budget reservation | `run_chain` (cooldowns file, JSONL receipts; `HARNESS_MODEL_COOLDOWN_S`) |

## Stopping processes (`pods/proctree.py`)

Stopping a process means stopping its tree **and** the process groups it leads: killing by parent
pid reaches only direct children, and forked workers re-parented to init keep running (and
holding memory, locks, ports). The set comes from one snapshot (`plan`); the caller's own lineage
is never touched; KILL goes only to processes that are still the same ones (same group, not
younger than first seen). A process table that cannot be read is "cannot tell" (exit 3), never
"all gone". It does not judge ownership — that is a gate's job, with the session transcript.

## Rules that span modules

- **Agents produce, code decides.** No agent turn decides whether to proceed; the orchestrator and
  scheduler do, from state files.
- **The executor commits and pushes, agents do not.** `SubprocessGit.commit_push` has no path that
  skips hooks; a hook rejection is fed back to the implementing agent verbatim, bounded by
  `MAX_IMPL_PUSH_ATTEMPTS`.
- **Rate limits are not failures** anywhere in the pipeline: not counted toward failure bounds, not
  a review round; the watermark only moves when feedback was really handled.
- **Every wait is bounded** (`schema.MAX_*`) and ends in `needs_human`. Nothing merges.

## Planned here

The unattended dispatcher (watchdog, rate-limit resume, account switching), pod lifecycle tools,
adversarial change review and mutation probes, model routing on top of an external account-pool
package. They arrive in later migration steps, each with tests, configuration keys and plugins as
described in `core.md`.

## Pitfalls

(none yet)
