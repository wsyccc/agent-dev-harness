# AGENTS.md — working in agent-dev-harness

**This repository is PUBLIC.** Every byte you commit — file contents, file names, commit messages,
tag names — can be read by anyone, forever (forks and caches keep pushed history). Read §2 before
you write anything.

## 1. Where things are

| Path | What | Design doc (read before changing code there) |
| --- | --- | --- |
| `harness/core/` | config registry, plugin resolution, state files (`statestore`, `atomicio`, `flockwait`), `ratelimit`, `cardid`, `pathglob`, `IssueTracker` seam | `docs/design/core.md` |
| `harness/plugins/` | seam implementations that talk to third-party tools (`tracker/`, `codehost/`, `notifier/`), and whose text may reach an agent (`trust`) | `docs/design/core.md` |
| `harness/knowledge/`, `harness/board/` | duplicate check for filed issues (`dedup`); `board/` is reserved (no code yet) | `docs/design/core.md` |
| `harness/pods/`, `harness/dispatch/`, `harness/review/`, `harness/models/` | scheduler, occupancy, process trees; agent seam, feature pipeline, unattended dispatch + watchdog; review loop + arbiter; model-call chain | `docs/design/pipeline.md` |
| `harness/service/` | the loop from ticket to pull request, setup check, service files | `docs/design/service.md` |
| `harness/gates/`, `harness/hooks/` | pure command verdicts (hook bypass, exit codes, shared work tree, Stop-time wait), read gate, Claude Code hook wrappers | `docs/design/gates.md` |
| `harness/prepush/`, `harness/leakguard/`, `githooks/`, `.github/`, `.harness/` | leak gate, pre-push test scope, release tags, push holds, test-first push, CI | `docs/design/push-gates.md` |
| `devtools/`, `.claude/`, `tests/conftest.py` | this repo's own dev contract (setup, repo hooks, knowledge-base lint) | `docs/design/dev-gates.md` |
| `commands/`, `examples/` | workflow commands (reserved) and runnable examples / private-config templates | `docs/design/core.md` |

`devtools/kb which <path>` prints the area of any path and exactly which documents the read gate
wants you to have read first. The knowledge-base index is `docs/README.md`.

## 2. Hard rules (enforced by machines; the prose is the intent)

1. **Nothing private goes into this repo.** No company / product / team-repo names, no colleagues'
   names or accounts, no internal hosts, IPs, domains or absolute home paths, no chat-tool ids,
   no tokens or keys (not even realistic-looking samples), no private knowledge (incident details,
   internal ticket ids), no internal tool names of a private deployment. Generic lessons are
   welcome — rewritten without any of the above. **When unsure, leave it out** and say so in your
   report; deleting after a push is not a fix.
   - Enforced by the **leak gate** on `pre-commit` (staged lines + file names), `commit-msg` and
     `pre-push` (every new commit, file names, tag and ref names, and the full pushed tree):
     built-in shapes + a private denylist that lives **outside** the repo
     (`HARNESS_LEAK_DENYLIST`). A missing denylist blocks. CI runs gitleaks + the built-in shapes.
2. **Git hooks are never skipped.** No `--no-verify`, `git commit -n`, `HUSKY=0`, `SKIP=…`,
   `-c core.hooksPath=…`, `git config core.hooksPath <other>`, and no inline
   `HARNESS_LEAK_DENYLIST=… git push` (blocked by `devtools/hooks/bash_gate.py`).
   A red hook means: fix what it reports.
3. **Read before you write.** Writing any file here requires having read this file in full; writing
   code also requires `REVIEW_GUIDE.md`, `docs/README.md` and the area's design doc (blocked by
   `devtools/hooks/read_gate.py`). "Read" = the Read tool without offset/limit, or `cat <file>`.
4. **Tests run on every push** (`githooks/pre-push`, after the leak gate): the full suite, or the
   guard subset only when a green full-suite receipt on this machine already covers every changed
   non-cheap path (`harness/prepush/receipt.py`). Release tags `vX.Y.Z` are checked against
   `__version__`, `CHANGELOG.md` and the remote `main`.
5. **Do not pipe away exit codes** of `git push`, `pytest` etc. (`… | tail` on a push hides a
   rejection; blocked by the bash gate).

## 3. Setting up

```bash
devtools/setup-dev            # .venv + dev deps, core.hooksPath=githooks, exec bits; then self-check
devtools/setup-dev --check    # check only
```

The leak gate needs your **private denylist**: copy `examples/private/leak-denylist.txt` to
`~/.config/agent-dev-harness/leak-denylist.txt` (or anywhere outside every repo and set
`HARNESS_LEAK_DENYLIST`) and fill in the names that must never appear here. An empty list is
allowed — it means "nothing private" — but a missing one blocks every commit and push.
Configuration keys: `.env.example` (generated from `harness/core/config.py`).

## 4. How to work

1. Read `REVIEW_GUIDE.md` (rules and definition of done) and the design doc of the area you touch.
2. Keep decisions in pure functions with tests; IO stays thin. Standard library only in `harness/`.
3. Tests: `.venv/bin/python -m pytest -q -n 4` (offline, a few seconds). New behaviour = new test;
   a new lock is shown red against the old code first.
4. Behaviour change = the area's design doc changes in the same commit. New file = a route in
   `devtools/lib/kb.py` (the lint fails otherwise). New config value = a `Key` in
   `harness/core/config.py` + `python -m harness config --example > .env.example`.
5. Commit with explicit paths (`git add <paths…>`; never `-a` / `-A`), English messages, no
   internal ids. Push with `git push origin HEAD:main`; check it landed
   (`git fetch -q origin && git merge-base --is-ancestor HEAD origin/main`).
6. Before every push, read your own diff once more with §2.1 in mind (`git log -p origin/main..HEAD`):
   the gate knows shapes and the names it was given, not every private fact.

## 5. Knowledge

- Index: `docs/README.md`. Design docs: `docs/design/<area>.md`.
- Pitfalls: `docs/pitfalls/<area>/<topic>.md`, linked from the area's design doc; format in
  `docs/pitfalls/README.md`. A new generic pitfall gets a card **and** a test that would go red.
