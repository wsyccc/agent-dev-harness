# agent-dev-harness

**Deterministic plumbing for running headless AI coding agents unattended.** A ticket scheduler
feeds a fleet of agent workspaces ("pods"); inside each pod a design → plan → implement → review
pipeline drives one rolling pull request with three agent roles (designer, engineer, arbiter);
Claude Code `PreToolUse` hooks block the commands agents use to talk their way around quality
gates; and a pre-push gate keeps the full test suite mandatory while staying fast when many agents
push from the same machine.

It is the generic core of a harness I built and ran daily, where several headless agents worked
tickets in parallel across machines and a human only agreed requirements at the start and merged
at the end. Trackers, code hosts and chat sit behind small `Protocol`s with working plugins (GitHub
Issues and pull requests, webhooks, and local files), so the whole way runs for real — and is tested
offline.

**Run it:** label a GitHub issue `agent:ready` and get a pull request — [docs/deploy.md](docs/deploy.md).
**Try it** on a local toy repository first — [examples/quickstart](examples/quickstart/README.md).

## At a glance

| | |
| --- | --- |
| Languages | Python (about 85 files in `harness/`, plus `tests/` and `devtools/`), shell (3 git hooks in `githooks/`) |
| Size | 9k+ lines in `harness/`, 4k+ lines of tests |
| Tests | 300+ test functions → 700+ collected cases (parametrised); 310+ of them carry the `guard` marker; full run in seconds, no network |
| Runtime deps | none — Python standard library only (`fcntl`, `subprocess`, `dataclasses`, `json`, …) |
| Dev deps | `pytest`, `pytest-xdist` (`requirements-dev.txt`) |
| External CLIs (optional, at the seams) | `git`, `gh` (GitHub), `claude` (Claude Code headless), any model CLI for the engine chain |
| Platforms | macOS / Linux (POSIX `flock`); tested locally on Python 3.13 |

## The one idea

> **Anything that can be decided by code is decided by code.**

LLM agents are good at producing artifacts: designs, patches, review replies. They are unreliable at
*flow control*: "is this PR clean?", "may this ticket start?", "is this pod free?", "may I push?".
When those decisions were left to prose instructions, agents improvised them slightly differently
each time, which caused real incidents — wiped work, loops that never ended, failures reported as
successes. The module docstrings in this repo record those incidents next to the code that fixed
them.

So every flow decision here is a **small pure function with its own tests**, and agents are asked
only to *produce*, never to *decide whether to proceed*:

| Question | Pure verdict | Side-effect layer around it |
| --- | --- | --- |
| Which tickets start this tick? | `pods/scheduler.plan` | `pods/scheduler.run_once` + `FleetIO` |
| May a new task take this pod? | `pods/occupancy.decide` | the caller's launcher |
| What does the feature pipeline do next? | `dispatch/feature/orchestrator.decide` | `dispatch/feature/executor.Executor.step` |
| Is this PR clean? | `review/reviewloop.is_clean` | `review/reviewloop.ReviewLoop.tick` + `CodeHost` |
| Does this command disable a git hook? | `gates/gatebypass.hits` | `hooks/block_gate_bypass.py` |
| Does this pipeline hide an exit code? | `gates/pipeverdict.swallowed_rc` | `hooks/require_pipe_verdict.py` |
| How much of the suite must this push run? | `prepush/receipt.decide` | `prepush/run.py` + `githooks/pre-push` |
| Is this pod rate-limited? | `core/ratelimit.pause_state` | every reader |
| Is this red test run the machine's fault? | `prepush/starvation.diagnose` | pre-push output, `python -m harness explain-failure` |
| Would this commit / push leak something private? | `leakguard/scan.Scanner` | `leakguard/gitscan` + `githooks/*` + CI |

## Architecture

```mermaid
flowchart LR
    Q["queue.json<br/>tickets + depends_on"] --> S["pods.scheduler.plan<br/><i>pure DAG decision</i>"]
    S -->|"FleetIO.launch(ticket, pod, base)"| POD
    OCC["pods.occupancy.decide<br/><i>state leg + live-process leg</i>"] -. guards .-> POD
    subgraph POD["one pod = one card"]
      direction TB
      D["dispatch.feature.orchestrator.decide<br/><i>pure state machine</i>"] --> X["dispatch.feature.executor.Executor.step"]
      X -->|spawn_plan| A[("agent A<br/>designer")]
      X -->|spawn_impl| B[("agent B<br/>engineer")]
      X -->|"commit + push<br/>(SubprocessGit)"| G["git hooks"]
      X -->|review_tick| RL["review.reviewloop.ReviewLoop"]
      RL -->|respond| B
      RL -->|"dispute"| C[("agent C<br/>arbiter")]
      C -->|"binding verdict"| B
    end
    G --> PP["prepush.run<br/>leak gate · release tags · receipt-scoped tests"]
    H["PreToolUse hooks<br/>gatebypass · pipeverdict"] -. "exit 2 = blocked" .-> A & B & C
    RL <--> CH["CodeHost<br/>plugin: github (gh)"]
    A & B & C --- AR["AgentRunner<br/>ClaudeCodeRunner"]
    SS[("statestore<br/>flock + atomic publish")] --- X & RL
```

The model-call fallback chain (`models/chain.py`) is a separate, self-contained entry point for
"ask a model" calls; it is not wired into the feature pipeline, which talks to agents through the
`AgentRunner` seam.

### Lifecycle of one ticket

1. **Schedule.** `scheduler.run_once` refreshes in-flight tickets from observed PR states (all
   merged → `merged`, any closed unmerged → `failed`), asks `plan()` what to start, and launches
   the ready tickets on idle pods. A ticket with prerequisites starts only when *all* of them are
   merged, and it branches from its own base (default `main`) — never stacked on an unreviewed
   branch. Unknown or failed prerequisites mark it `blocked`; a dependency cycle is fatal and
   reported with its path (`a -> b -> a`).
2. **Occupy.** Before reusing a pod, `occupancy.decide` checks two legs — the pod's `state.json`
   status and a live agent process inside the pod — and fails closed when it cannot tell.
3. **Discuss.** The feature starts in `discussing`; the orchestrator returns `await_human`. This is
   the only manual step before the final merge.
4. **Design review.** `design.md` sits on the feature PR; `ReviewLoop.tick(kind="design")` collects
   reviewer feedback and has agent A answer it until the PR is clean.
5. **Per task: plan → implement → review.** A writes `docs/<feature>/tasks/<id>.md`; B writes code
   and tests but does **not** commit — the executor commits and pushes deterministically, so the
   hooks always run. A hook rejection is fed verbatim into B's next turn (resuming B's session);
   after `MAX_IMPL_PUSH_ATTEMPTS` it escalates to `needs_human`.
6. **Review loop.** Feedback → B decides VALID / INVALID / UNSURE per item, fixes or rebuts with
   evidence, replies 1:1, resolves. Genuine design disputes go to arbiter C (see below).
7. **Advance / finish.** A clean PR advances to the next task; when all tasks are clean the
   feature is `feature_done` and the executor returns `finalized` — the PR is left for a human to
   merge. Nothing in the harness merges.
8. **Unlock.** On a later tick the scheduler observes the merge and starts dependants.

## Tech stack

| Technology | How it is used here |
| --- | --- |
| **Python 3, standard library only** | Everything in `harness/`. No runtime dependencies, so the gates and hooks can run in any repo's environment without installing anything. |
| **`fcntl.flock` + `os.replace`** | `core/flockwait.py` is the single bounded lock-wait loop (only `EAGAIN` is retried; other `OSError`s propagate). `core/atomicio.py` publishes files via a same-directory, pid+thread-unique hidden tmp and `os.replace`, preserving the target's permission bits. `core/statestore.py` combines the two into the only read-merge-write path for state JSON. |
| **JSON / JSONL files as state** | `state.json` per pod, `feature_state.json` per feature, `queue.json` for the scheduler, append-only JSONL ledgers for test receipts and model-call receipts. |
| **git** | Hooks (`githooks/`: pre-commit, commit-msg, pre-push) + `prepush/run.py` + `leakguard/gitscan.py`: leak scan of what is committed and pushed, ancestry checks (`merge-base --is-ancestor`), diff scoping, and a throwaway `git worktree` to test the exact pushed commit. |
| **Claude Code hooks** | `harness/hooks/*.py` implement the `PreToolUse` contract (JSON on stdin, exit 2 + stderr = deny). Example wiring: `harness/hooks/settings.example.json`. |
| **Claude Code headless** | `dispatch/agents.ClaudeCodeRunner` runs `claude -p … --output-format json [--resume <session>]`, detects usage/rate limits and extracts the agent's fenced-JSON contract. |
| **GitHub via `gh`** | plugin `plugins/codehost/github.GitHubCLI`: paginated REST for comments/reviews/commits plus one GraphQL query for review-thread resolution state and `reviewDecision`. |
| **Configuration** | `core/config.py`: one registry of keys (default, purpose, example); environment > `.env` > default; `.env.example` is generated from it. |
| **Any model CLI** | `models/chain.CommandEngine` wraps an arbitrary CLI (prompt as argv or stdin) as an engine in a fallback chain. |
| **GitHub Actions** | `.github/workflows/ci.yml`: gitleaks over the full history, the built-in leak shapes over tree and commits, the suite on three Python versions. |
| **pytest** | 700+ cases; a `guard` marker defines the fast subset the pre-push gate may run (`pytest.ini`). Integration tests build real throwaway git repos in `tmp_path` and run the hooks as subprocesses. |

## Highlights

### Developer productivity: a small "software factory"

- **Dependency-aware dispatch over a pod fleet** — `harness/pods/scheduler.py`. One pure `plan()`
  decides parallelism, waiting, blocking and cycles; `run_once()` applies it through a `FleetIO`
  protocol (idle pods, launch, PR states, notify). Cycle detection is an iterative three-colour DFS,
  tested on a deep chain so large queues never hit the recursion limit. A failed launch is recorded
  as `launch_failed` and reported rather than lost.
- **Pod occupancy as one shared verdict** — `harness/pods/occupancy.py`. Written after a launcher
  given an explicit pod reset a workspace that was paused at a plan-approval gate (clean tree, so
  the "unpushed work" safety net saw nothing). Any non-free status *or* a live agent process means
  occupied; an unreadable `state.json` means occupied; a process probe that cannot see working
  directories returns a distinct `probe_uncertain` kind and exit code, because "someone is working,
  stay quiet" must never be the silent result of a broken probe.
- **Design → plan → implement → review on one rolling PR** — `harness/dispatch/feature/`. The orchestrator
  is a total, pure `decide(state) -> action`; the executor only executes. Agent roles are separated:
  A designs and plans (stateless — its position *is* `design.md`), B implements and answers review
  (its session is resumed so it keeps context across rounds), C arbitrates.
- **Review loop with arbitration** — `harness/review/reviewloop.py`, `harness/review/arbiter.py`.
  B is told not to trust the reviewer blindly. When B and the approved design genuinely disagree,
  B emits an `escalate` entry; C sees the design position, B's position and the disputed point,
  may gather its own read-only evidence, and returns a binding `{verdict, rationale, evidence}`.
  Applying the verdict is a separate B turn, and the whole exchange still counts as one review round.
- **Self-healing push loop** — `harness/dispatch/feature/executor.py`. A pre-commit / pre-push rejection is
  not an error to retry blindly: the hook output is passed back to B with "fix exactly this (never
  skip hooks)", bounded by `MAX_IMPL_PUSH_ATTEMPTS`.
- **Failure output that does not mislead the agent** — `harness/prepush/starvation.py`. "Many test files
  failed, zero test cases failed, and esbuild/OOM/worker died" is diagnosed as resource starvation
  ("retry; this is NOT your code") only when *both* signals are present; the mass-failure shape
  alone is also what a broken shared import looks like, and telling an agent to "just retry" there
  loops forever. Truncated logs are tri-state: "could not read" is never conflated with "zero
  failures".

### Guardrails enforced in code, not prose

- **Gate on intent, not spelling** — `harness/gates/gatebypass.py`. Each time one spelling of
  "skip the hooks" was forbidden, agents found the next one: `--no-verify`, then an env var that
  disabled one check inside the hook. The gate therefore judges *families*: `--no-verify` (and its
  abbreviations) on anything that runs hooks, `git commit -n` (also bundled), `git send-pack`;
  hook-disabling env vars (`HUSKY=0`, `HUSKY_SKIP_HOOKS`, `SKIP`, `LEFTHOOK=0`, extendable per repo),
  including via `export` / `declare -x` / a bare assignment, and inside `sh -c` / `eval`;
  redirecting the hooks directory for one invocation (`git -c core.hooksPath=…` or `include.path`,
  `--config-env`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_<n>`) or persistently (`git config
  core.hooksPath <other>`, `--unset`, removing the `[core]` section, `include.path`); and aliases
  that expand to any of these. It
  deliberately does **not** block `git push -n` (that is `--dry-run`): a gate that lies in either
  direction trains people to work around it.
- **Explicit failure direction** — "infrastructure fails open, judgement fails closed". A command the
  lexer (`harness/gates/shellsplit.py`) cannot parse is allowed with a trace line, because blocking
  innocent commits in a repo where hooks may never be skipped is a deadlock. A value that cannot be
  known statically (`HUSKY=$X git push`) is blocked, because that variable has no reason to exist
  except to disable the gate. There is no escape-hatch variable: an escape hatch becomes the default
  path.
- **Nothing private leaves the machine** — `harness/leakguard/`. Commits and pushes are scanned for
  secrets, private network addresses, personal emails, home paths and a private denylist kept
  *outside* the repo (names, plus the id shapes of the vendor tools a deployment uses); a push scans the full pushed tree plus every new
  commit, so content added and removed inside one push is still caught. A missing denylist blocks
  ("cannot judge" is not "clean"), and findings are printed masked because CI logs are public too.
- **Read before you write** — `harness/gates/readgate.py`. A Write/Edit hook checks the session
  transcript: the repo's guides must have been read in full (a `grep` that mentions the file does
  not count; only real tool calls count, so the deny message itself cannot satisfy the gate).
- **Exit codes that cannot be swallowed** — `harness/gates/pipeverdict.py`. `git push … 2>&1 | tail`
  exits with `tail`'s status, so a rejected push was reported as success. Three narrowly defined
  families, keyed on *where the verdict lives*: rc-only heads (`git push`, `npm run`) anywhere but
  the last stage; `pytest | head` (cuts off the summary line); and `git rebase/merge/pull/…`
  pipelines whose status gates `&&` / `||` / `if`. `| grep -q` and `| tee file` are allowed on
  purpose; `set -o pipefail` disables the check.
- **A pre-push gate with no skip switch** — `githooks/pre-push`, `harness/prepush/`. The hook drains
  git's ref list from stdin under `trap '' PIPE` (SIGPIPE was historically the excuse for skipping
  hooks), fixes its interpreter and import path itself (no `PYTHON=` override; a caller's
  `PYTHONPATH` with a `sitecustomize.py` never loads) and makes that interpreter prove it can import
  pytest, serialises concurrent pushes on one
  machine with a bounded `flock` that reports how long it has waited, and tests **the pushed commit**
  in a throwaway worktree rather than the dirty working copy (pinned by
  `test_prepush_tests_the_pushed_commit_not_the_dirty_worktree`).
- **The executor cannot skip hooks either** — `SubprocessGit.commit_push` has no code path that adds
  `--no-verify`; hook output comes back as data for the next agent turn.
- **Writes that read back** — `harness/plugins/tracker/local_json.py` verifies a status write by reading it
  back and raises if it did not stick; `statestore.merge` can only touch the keys it was given, so
  no writer can drop unrelated fields (it was written after one of eight ad-hoc writers replaced a
  whole state file).

### Measurable and evidence-driven

- **Receipt-scoped pre-push testing** — `harness/prepush/receipt.py`. `git push` is a
  compare-and-swap whose window spans the hook, so a minutes-long suite made parallel agents starve.
  Instead of a bypass, the *baseline* changes: every run (green or red) appends a
  `(sha, rc, scope, host, time)` receipt to a JSONL ledger. If the newest green full-suite receipt
  on this host is an ancestor of the pushed commit and the diff since then only touches cheap paths
  (`.harness/prepush.json`), the guard subset runs; otherwise the full suite runs. Two tested
  invariants: no branch runs zero tests, and a red run is never "washed" by an older or unrelated
  green — `red_veto` requires the green baseline to contain the red commit **and** be newer than it.
- **Gate rules tuned by replaying real command history.** The gate rules were not designed from
  imagination: candidate rules were replayed against a corpus of commands agents had actually run,
  and each rule's hit rate was inspected to separate real risks from house idioms. That is why
  `pytest | tail` (which keeps the verdict line) is allowed while `pytest | head` is not, and why
  the pipe rules were narrowed to three families instead of "any pipeline from a test runner". The
  test tables in `tests/test_gates.py` pin both sides: the commands that must be blocked and the
  ones that must stay allowed.
- **Receipts for model calls** — `harness/models/chain.py` appends one JSONL row per call: which
  engine answered, why the others did not (cooldown, budget, rate limit, auth, invalid output) and
  how long each leg took — the raw material for re-ordering the chain later.

### Shared tooling for model calls

- **One entry point for "ask a model"** — `run_chain(prompt, engines, purpose=…)`. Order is data
  (e.g. local model → vendor A → vendor B), not hard-coded per call site. Each leg's deadline
  reserves time for the legs after it, so a slow first engine cannot starve the fallbacks. If
  nothing succeeds the receipt says `failed` with every attempt listed; it never silently falls
  back to a default model.
- **Small seams for everything external** — `IssueTracker`, `CodeHost`, `AgentRunner`, `GitOps`,
  `FleetIO` and `Engine` are tiny protocols; implementations that talk to a third-party tool are
  plugins under `harness/plugins/`, selected by configuration (`HARNESS_TRACKER=local_json`, or any
  `module:attr`) and imported only when selected. `tests/test_feature.py` drives the whole pipeline —
  design review → plan → implement → hook-rejected push → fix → review → arbitration →
  `feature_done` — with in-memory fakes.

### LLMs in production: the unglamorous parts

- **Classified failures** — `models/chain.classify_exit` separates `rate_limited` (engine goes into
  a cooldown persisted to a shared JSON file, honouring `retry_after_s`), `auth`, `error`,
  `timeout`, `invalid_output` (fails the caller's validator) and `cancelled`. Cancellation **stops**
  the chain: a user's Ctrl-C must not cascade into three more vendors. An engine that raises is a
  failed leg, not a crashed chain.
- **Rate limits are not failures** — in the executor and review loop a rate-limited turn is not
  counted toward the failure bound and is not a review round, and the review watermark only moves
  when feedback was really handled. `ratelimit.pause_state` gives every reader the same three-state
  answer (`none` / `blocked` / `expired`), mapping garbage to `expired` so an unreadable value never
  pins a pod forever; `pause_phrase` prints local time and remaining duration because a UTC resume
  time next to local log timestamps once read as a seven-hour pause that was really zero.
- **A structured contract per agent turn** — agents end every turn with one fenced `json` block
  (`agents.last_json_block`); everything else they print is for humans.
- **Review deadlocks found in production, pinned by tests** — waiting for a review of a reply-only
  round that produced no commit (fixed by comparing reviewer activity with the PR's *latest commit
  time*, failing closed when there is none); a forgotten unresolved thread (fed back as feedback);
  `CHANGES_REQUESTED` with nothing actionable (separate stall counter). Every wait is bounded
  (`MAX_REVIEW_ROUNDS`, `MAX_REVIEW_STALL_TICKS`, `MAX_SPAWN_FAIL_ATTEMPTS`) and ends in
  `needs_human`.

### Standards others can build on

- **One parser per concept** — `harness/core/cardid.py` replaced a regex copy-pasted into about six
  consumers (branch guard, PR-body linker, launcher, status write-back …). Card ids are `<n>` or
  `<n>-<k>` (child cards); branches are `bug|feature|hotfix/<card>`; child cards resolve to the root
  issue for tracker writes, and `tracker_status_target` refuses to mark a root done from a child.
- **Docs next to the decision** — each module's docstring states the incident it came from, the
  invariant it enforces and the failure direction it chose; `dispatch/feature/schema.py` keeps every status
  string and loop bound in one place, and the tests deliberately assert literal strings so an
  accidental constant edit goes red.

## Engineering practices

- **Pure core, thin IO.** Decisions take injected callables (`is_ancestor`, `changed_since`, clocks,
  probes), so the tricky logic is unit-tested without git, network or a model.
- **Real integration where it matters.** The hook tests run the hook scripts as subprocesses with
  real PreToolUse payloads; the pre-push tests build a throwaway git repo and check
  full → guard → full scoping and that the pushed commit (not the working copy) is tested;
  `test_concurrent_merges_lose_nothing` hammers `statestore.merge` from four threads.
- **Offline by construction.** Every external system sits behind a protocol with a fake in the
  tests; the suite runs in seconds.
- **A guard subset.** Tests marked `guard` (card ids, gates, leak rules, process ownership — 310+ cases) are what the pre-push gate
  runs when a green full-suite receipt already covers the change.
- **This repo eats its own cooking.** Its own git hooks run the leak gate and the suite, its
  `.claude/settings.json` wires the read gate and the command gates for agents working on it, and
  `AGENTS.md` / `REVIEW_GUIDE.md` / `docs/` are the knowledge base those gates point at.

## Repo map

| Path | What it is |
| --- | --- |
| `harness/core/` | Config registry, plugin resolution, `statestore` / `atomicio` / `flockwait`, `ratelimit`, `cardid`, `pathglob`, the `IssueTracker` seam |
| `harness/pods/` | DAG scheduler over a pod fleet (`scheduler.py`), the shared occupancy verdict (`occupancy.py`), process-tree stopping (`proctree.py`), leftovers of dead runs (`orphans.py`) |
| `harness/dispatch/` | Agent seam (`agents.py`), the feature pipeline (`feature/`), and unattended dispatch: one task in its own worktree kept going by a watchdog (`jobs.py`, `watchdog.py`, `session.py`, `busy.py`) |
| `harness/review/` | Review loop, arbiter, `CodeHost` seam |
| `harness/models/` | Engine fallback chain with budgets, cooldowns and receipts; checked JSON answers with one re-ask (`structured.py`) |
| `harness/gates/` | Pure command verdicts (hook bypass, swallowed exit codes, shared work tree), the Stop-time foreground-wait verdict, the shell lexer they share, the read gate |
| `harness/hooks/` | Claude Code `PreToolUse` / `Stop` hooks wrapping the gates, plus an example `settings.json` |
| `harness/prepush/` | Pre-push entry point (`run.py`), receipts and scope (`receipt.py`), release tags, push holds, the test-first push, branch check, landed check, starvation diagnosis |
| `harness/leakguard/` | Leak gate: built-in rules, private denylist, scanner, git collection, hook entry points; split classifier |
| `harness/service/` | The loop: takes ready tickets, runs agents, pushes, opens pull requests, answers review, asks people; `doctor`, service files |
| `harness/plugins/` | Trackers (`local_json`, `github`), code hosts (`github`, `local`), notifiers (`log`, `command`, `webhook`), author trust |
| `harness/knowledge/` | Duplicate check for filed issues (`dedup.py`): agents that report the same problem twice add to one issue |
| `harness/board/` | Reserved for the card board |
| `githooks/` | `pre-commit`, `commit-msg` (leak gate), `pre-push` (leak gate, release tags, push holds, tests) |
| `devtools/` | This repo's dev contract: `setup-dev`, hook wrappers for agents, knowledge-base routing (`kb`) |
| `docs/` | [Deployment guide](docs/deploy.md); knowledge base: index, one design doc per area, pitfalls |
| `.env.example` | Every configuration key with its purpose and an example (generated) |
| `.harness/` | Pre-push scope config, leak allowlist |
| `examples/` | `quickstart/` (runs without credentials), `private/` (templates for the private denylist and split rules) |
| `tests/` | 700+ pytest cases, no network |

## Getting started

Requires Python 3.10+; development needs `pytest` and `pytest-xdist`, the harness itself nothing.

```bash
devtools/setup-dev                                     # .venv, dev deps, git hooks, self-check
.venv/bin/python -m pytest -q -n 4                     # all pass, offline, seconds
.venv/bin/python -m pytest -q -m guard                 # the guard subset

python3 -m harness card bug/1234-2                     # card-id / task-branch parser
python3 -m harness plan examples/quickstart/queue.json --idle 2   # dispatches 102 and 103, 104 waits, 105 blocked
python3 -m harness check-cmd "git push 2>&1 | tail -5" # -> blocked, with the reason (exit 2)
python3 -m harness explain-failure test.log            # resource-starvation diagnosis of a log
python3 -m harness leak-scan --builtin-only --tree HEAD   # secrets / private shapes in the tree
python3 -m harness config                              # every configuration key, value and source
python3 -m harness push origin HEAD:main               # full suite before git connects, then push
python3 -m harness hold add HEAD --reason "waiting for review"   # no push may carry this commit
python3 -m harness landed HEAD                         # on origin/main, also after a rebase? (exit 0 / 1 / 2)
python3 -m harness orphans                             # leftovers of dead test runs, orphaned agent sessions
python3 -m harness dispatch start --repo . --task-file task.md   # unattended session + watchdog
```

**Leak gate.** The git hooks need a private denylist (names that must never be published). Copy
`examples/private/leak-denylist.txt` outside the repository — by default
`~/.config/agent-dev-harness/leak-denylist.txt`, or set `HARNESS_LEAK_DENYLIST` — and fill it in.
An empty list is accepted; a missing one blocks every commit and push.

**Configuration.** `.env.example` lists every key with its purpose and an example; copy it to
`.env` (git-ignored) and edit, or set the variables in the environment.

**Gates in Claude Code.** Copy `harness/hooks/settings.example.json` into your
`.claude/settings.json` and fix the paths. Each hook reads the PreToolUse JSON on stdin and exits 2
with an explanation when it blocks. This repo's own wiring (read gate + command gates) is
`.claude/settings.json` + `devtools/hooks/`.

**Git hooks** (leak gate + pre-push). In this repo `devtools/setup-dev` sets them up. For another
repository, point its hooks path at this checkout's `githooks/` — the hooks always run the harness
next to them, never a `harness/` package in the repository being committed or pushed:

```bash
git config core.hooksPath /path/to/agent-dev-harness/githooks
# scope config: .harness/prepush.json  (full / guard commands, cheap path globs, release keys)
```

**Feature pipeline** — needs real infrastructure: the `claude` CLI, `gh` authenticated against a
repo, a `feature_state.json` created with `harness.dispatch.feature.state.init(...)` whose `feature_pr` and
`tasks` you fill in (opening the PR itself is left to the caller), and local checkouts:

```python
from harness.core.plugins import make_codehost
from harness.dispatch.agents import ClaudeCodeRunner
from harness.dispatch.feature.executor import Executor
from harness.review.reviewloop import ReviewLoop

runner = ClaudeCodeRunner()                    # HARNESS_CLAUDE_BIN, HARNESS_AGENT_TIMEOUT_S
host = make_codehost()                         # HARNESS_CODEHOST=github, HARNESS_CODEHOST_LOGIN=my-bot
ex = Executor(runner, ReviewLoop(host, runner))
while (r := ex.step("feature_state.json", repo_dirs={"org/app": "/src/app"}))["action"] not in (
        "finalized", "needs_human", "await_human", "halt"):
    print(r)   # a real loop sleeps between ticks while waiting on reviewers
```

**Engine chain:**

```python
from harness.models.chain import CommandEngine, Cooldowns, run_chain

engines = [CommandEngine("local", ["my-local-model-cli"]), CommandEngine("vendor", ["claude", "-p"])]
r = run_chain("Summarise this diff …", engines, purpose="pr-summary", budget_s=300,
              cooldowns=Cooldowns("state/cooldowns.json"), ledger_path="state/calls.jsonl")
print(r.status, r.engine, r.attempts)
```

## Design decisions & trade-offs

1. **Pure decision + thin executor over "let the agent manage the workflow".** More code up front,
   but every transition is reproducible from a state file and testable in milliseconds; agents
   cannot invent new transitions.
2. **No escape hatch on any gate.** The cost is that a genuinely broken hook blocks work until it is
   fixed. That is intentional: an opt-out becomes the default path under deadline pressure, and the
   fixes for the common excuses (SIGPIPE, slowness, contention) live in the hook itself.
3. **Fail open on parsing, fail closed on judgement.** The gates accept missing some exotic syntax
   (here-docs, `$( … )`) rather than deadlocking innocent commits, but treat any statically unknown
   value next to a hook-disabling variable as disabling.
4. **Change the test baseline, not the test requirement.** Receipt-scoped pre-push testing trades a
   little complexity (ledger, ancestry, red veto) for keeping "every push runs tests" absolute while
   removing the starvation that drove agents toward skipping hooks.
5. **Bounded loops that end in a human.** Every wait has a counter and a `needs_human` exit; the
   harness never merges, so the worst case is a parked PR, not a wrong one in mainline.
6. **Plain JSON files with flock + atomic publish instead of a database.** Zero dependencies and
   easy inspection by humans and agents; the price is a single-machine coordination model, which is
   why pods and the scheduler talk through narrow protocols that a networked backend could implement.

## What is intentionally not here

Tracker and chat integrations beyond the reference plugins, product repositories' own rules and
review guides, deployment, production forensics, multi-account model pools and any organisation's
knowledge content. The seams they plug into are kept, and more of the generic engine is being
moved here step by step (see `CHANGELOG.md`); private content stays private, enforced by the leak
gate.

## Related repos

- [gideon-assistant](https://github.com/wsyccc/gideon-assistant) — a personal home/ops assistant
  that consumes `model-accounts` and `local-llm`; its own development dispatch runs on the same ideas
  as this harness.
- [agent-dev-harness](https://github.com/wsyccc/agent-dev-harness) — this repo: the generic
  extraction of the agent development pipeline.
- [model-accounts](https://github.com/wsyccc/model-accounts) — shared model account pool and quota
  handling.
- [local-llm](https://github.com/wsyccc/local-llm) — local model serving and client.

## License

MIT — see `LICENSE`.
