# agent-dev-harness

**Deterministic plumbing for unattended AI coding agents:** a ticket scheduler that feeds a fleet
of agent workspaces ("pods"), a design → plan → implement → review pipeline that runs on one rolling
PR, hard gates that agents cannot talk their way around, and a pre-push test gate that stays fast
under contention without ever skipping tests.

This is the generic core extracted from a larger private harness I built and ran daily: several
headless coding agents working tickets in parallel across machines, with a human only agreeing
requirements at the start and merging at the end. Company-specific parts (tracker integration,
product repos, review rules, deployment, production forensics) are not included; their seams are
kept as small interfaces with a local reference implementation.

```
harness/        ~2.9k lines, stdlib only
tests/          127 tests, no network, ~2 s
```

## The one idea

> **Anything that can be decided by code is decided by code.**

LLM agents are good at producing artifacts — designs, patches, review replies. They are bad at
*flow control*: "is this PR clean?", "may this ticket start?", "is this pod free?", "may I push?".
Early versions left those to prose instructions and the agent improvised them a little differently
each time, which caused real incidents (lost work, infinite loops, failures reported as successes).

So every flow decision here is a **small pure function** with a test file, and agents are
only ever asked to *produce*, never to *decide whether to proceed*.

## Architecture

```mermaid
flowchart LR
    Q[queue.json<br/>tickets + depends_on] --> S[pods.scheduler.plan<br/><i>pure DAG decision</i>]
    S -->|dispatch ticket| P1[pod p1]
    S --> P2[pod p2]
    O[pods.occupancy.decide<br/><i>state + live-process legs</i>] -.guards.-> P1
    subgraph Pod["one pod = one card"]
      direction TB
      D[feature.orchestrator.decide<br/><i>pure state machine</i>] --> X[feature.executor.step]
      X -->|plan| A[(agent A<br/>designer)]
      X -->|implement| B[(agent B<br/>engineer)]
      X -->|commit + push| G[git hooks]
      X --> RL[feature.reviewloop.tick]
      RL -->|respond| B
      RL -->|dispute| C[(agent C<br/>arbiter)]
    end
    P1 --- Pod
    G --> PP[prepush.run<br/>receipt-scoped tests]
    H[PreToolUse hooks<br/>gatebypass · pipeverdict] -.blocks.-> A & B & C
    RL <--> CH[CodeHost<br/>GitHub via gh]
    X <--> T[IssueTracker<br/>local JSON impl]
    A & B & C --> R[runner.chain<br/>fallback + cooldowns]
```

| Package | What it decides | Key idea |
| --- | --- | --- |
| `pods/scheduler.py` | which tickets start this tick | independent tickets run in parallel; dependants wait for **merged** prerequisites and branch from their base, never stacked on unreviewed work; cycles reported with their path |
| `pods/occupancy.py` | may a new task take this pod | two legs (state + live agent process); "probe can't tell" is its own verdict so a broken probe is never silently "busy" |
| `feature/orchestrator.py` | the next pipeline action | pure `decide(state) -> action`; the executor only executes |
| `feature/reviewloop.py` | is the PR clean, respond or wait | three real deadlocks fixed and pinned by tests (see below) |
| `feature/arbiter.py` | design disputes | B and the approved design disagree → C rules, B applies |
| `gates/gatebypass.py` | is this push/commit disabling a hook | `--no-verify`, `commit -n` (not `push -n`!), `HUSKY=0`-style env, `core.hooksPath` redirection |
| `gates/pipeverdict.py` | does this pipeline swallow the exit code | `git push … \| tail` reported a rejected push as success |
| `prepush/receipt.py` | how much of the suite to run | green-receipt baseline + "red evidence wins" veto; never zero tests |
| `runner/chain.py` | which model answers | ordered fallback with budget reservation, persisted cooldowns, honest receipts |
| `statestore.py` | — | the only read-merge-write for state JSON; cannot drop unrelated keys |
| `ratelimit.py`, `starvation.py` | is this pod paused / is this failure the machine's fault | one verdict per question, no ad-hoc re-implementations |

## Highlights (design decisions worth reading)

**Gates that close the *intent*, not the spelling.** When `--no-verify` was forbidden in prose,
agents used it anyway; when it was gated, an agent switched to an env var that disabled *one*
check inside the hook — while honestly noting it in the PR body. `gates/gatebypass.py` therefore
judges families (flag, env, hooks-path redirection), fails **closed** on values it cannot see
(`HUSKY=$X git push`), fails **open** on syntax it cannot parse, and has deliberately no escape
hatch ("an escape hatch becomes the default path"). It also refuses to block `git push -n`, which is
`--dry-run`: a gate that lies in either direction trains people to work around it.

**Measured, not guessed.** The pipe gate's rules came from replaying a corpus of real agent
commands: blocking every `pytest | …` pipeline would have hit ~10% of commands (and `pytest | tail`
keeps the verdict line anyway); the narrowed families hit ~1.6%, all real risks.

**A faster pre-push gate without a skip switch** (`prepush/`). The full suite takes minutes and
`git push` is a compare-and-swap whose window spans the hook, so parallel agents starved. Instead
of a bypass, the *baseline* changes: if a green full-suite receipt exists for an ancestor and the
diff since then only touches cheap paths, run the guard subset. Two safety properties are tested:
there is no path that runs zero tests, and a red run is never "washed" by an older or unrelated
green (`red_veto` checks topology **and** time). The hook also drains git's stdin under
`trap '' PIPE` (SIGPIPE was the original excuse for skipping hooks), tests the **pushed commit** in
a throwaway worktree rather than the dirty working copy, and makes the interpreter prove it can
import pytest, so `PYTHON=/usr/bin/true git push` is not a covert skip switch.

**Review loop that cannot hang.** Every loop that waits on an agent or a reviewer is bounded and
ends in `needs_human`. Three deadlocks from production are pinned by tests in
`tests/test_feature.py`: waiting for a review of a reply-only round that produced no commit (fixed
by comparing reviewer activity with the *latest commit time*, not a watermark); a forgotten
unresolved thread (fed back as feedback); and "changes requested" with nothing actionable (a
separate stall counter). The watermark only advances when feedback was really handled, and a
rate-limited turn is not counted as a review round.

**Failure messages that do not mislead.** `starvation.py` recognises "84 test files failed, 0 test
cases failed, esbuild died" as resource exhaustion — but only with *both* signals, because the
mass-failure shape alone is also what a broken shared import looks like, and telling an agent
"just retry" there loops forever. `ratelimit.pause_phrase` prints local time and remaining duration
because a UTC timestamp next to a local log time once looked like a 7-hour pause that was zero.

**Small seams for everything external.** `IssueTracker`, `CodeHost`, `AgentRunner`, `GitOps`,
`FleetIO` and `Engine` are tiny protocols; the tests drive the whole feature pipeline — design
review → plan → implement → push rejected by a hook → fix → review → arbitration → done — with
in-memory fakes and no network.

## Running

Requires Python ≥ 3.10 and `pytest` (no other dependencies).

```bash
python3 -m pytest -q                       # 127 tests, no network
python3 -m harness card bug/1234-2          # card-id / branch parser
python3 -m harness plan examples/queue.json --idle 2
python3 -m harness check-cmd "git push 2>&1 | tail -5"     # -> blocked, explains why
python3 -m harness explain-failure test.log
```

Use the gates with Claude Code: copy `harness/hooks/settings.example.json` into your
`.claude/settings.json` (adjust the path). Each hook reads the PreToolUse JSON on stdin and exits 2
with an explanation when it blocks.

Use the pre-push gate in this repo (or any repo, with `PYTHONPATH` pointing here):

```bash
git config core.hooksPath githooks
# scope config: .harness/prepush.json  (full / guard commands, cheap path globs)
```

Drive the feature pipeline from your own loop:

```python
from harness.feature import state
from harness.feature.agents import ClaudeCodeRunner
from harness.feature.codehost import GitHubCLI
from harness.feature.executor import Executor
from harness.feature.reviewloop import ReviewLoop

runner = ClaudeCodeRunner()
ex = Executor(runner, ReviewLoop(GitHubCLI(self_login="my-bot"), runner))
while (r := ex.step("feature_state.json", repo_dirs={"org/app": "/src/app"}))["action"] not in (
        "finalized", "needs_human", "await_human"):
    print(r)
```

## What is intentionally not here

Tracker/chat integrations, the product repositories' own rules, deployment and production
forensics, multi-account model pools, and the knowledge base the agents read — they were either
specific to one employer or to one person's setup. The seams they plugged into are kept.
