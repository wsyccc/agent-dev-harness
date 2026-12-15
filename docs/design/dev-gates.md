# devtools — this repo's own development contract

What an agent (or a person) working *on this repo* gets enforced, and where it lives.

| Piece | Path | Role |
| --- | --- | --- |
| Navigation + hard rules | `AGENTS.md` | read before writing any file |
| Rules + definition of done | `REVIEW_GUIDE.md` | read before writing code |
| Knowledge-base index | `docs/README.md` | read before writing code |
| Setup | `devtools/setup-dev` (`--check`) | `.venv` (python >= 3.10, `requirements-dev.txt`), `core.hooksPath=githooks`, exec bits; checks the private denylist exists |
| Hook interpreter | `devtools/hooks/run` | `.venv` python if present, else `python3` |
| Read gate | `devtools/hooks/read_gate.py` | `harness.gates.readgate` + `devtools/lib/kb.py::required_docs` |
| Bash gate | `devtools/hooks/bash_gate.py` | `harness.gates.gatebypass` (allowed hooks dir `githooks`) + `harness.gates.pipeverdict` + `harness.gates.sharedtree` |
| Stop gate | `harness/hooks/require_foreground_wait.py` | a headless session does not end its turn with background tasks running (`harness.gates.stopgate`) |
| Wiring | `.claude/settings.json` | Write/Edit -> read gate; Bash -> bash gate; Stop -> stop gate |
| Git hooks | `githooks/pre-commit`, `commit-msg`, `pre-push` | leak gate; pre-push also release tags + tests: full suite, or the guard subset when a green full-suite receipt covers the change (`push-gates.md`) |
| Knowledge routing + lint | `devtools/lib/kb.py`, `devtools/kb` | areas, routes, required reading, structure lint |

## setup-dev

Idempotent; `--check` changes nothing and exits 1 listing gaps. It never creates the denylist:
an auto-created empty list would silently switch the private half of the leak gate off. Without a
denylist every commit and push is blocked, which is the intended signal on a new machine.

## Read gate requirements (`devtools/kb which <path>`)

- any file in the repo: `AGENTS.md`;
- code (`kb.is_code`: under `harness/ devtools/ tests/ githooks/ examples/ .claude/ .github/
  .harness/`, or a root config file; never `.md`): also `REVIEW_GUIDE.md`, `docs/README.md` and
  the design doc of every area the path routes to.

## Knowledge-base lint (`devtools/kb check`, `tests/test_kb.py`)

`unrouted` (code file with no route), `dead-route`, `unknown-route-area`, `missing-doc`,
`index-missing` (index does not link an area doc), `orphan-doc` (design doc in no area),
`unknown-area-dir` / `too-deep` / `unlinked-pitfall` (pitfall cards), `doc-too-big` (a required
document over `MAX_DOC_BYTES`, i.e. no longer readable in one go — split it).

## Pitfalls

(none yet)
