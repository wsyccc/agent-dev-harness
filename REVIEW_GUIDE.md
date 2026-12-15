# REVIEW_GUIDE.md — rules and definition of done

For anyone changing or reviewing code in this repo. `AGENTS.md` is the map; this is the bar.

## 1. Iron rules

1. **Nothing private in a public repo.** Applies to file contents, file names, commit messages,
   tag names, PR / issue text. Private means: company, product, team-repo and business names;
   people (names, emails, accounts); environment (internal IPs, hosts, domains, absolute home
   paths, chat-tool ids, database names and queries); credentials (keys, tokens, `.env` values —
   samples use obviously fake shapes: `example.com`, `sk-test-…`, `192.0.2.x`); private knowledge
   (incident details, internal ticket ids, session logs); internal tool names of a private
   deployment. Generic lessons may be written, rewritten free of all of the above. Unsure = leave
   it out and flag it. The leak gate is a floor, not the review: reviewers read for meaning too.
2. **Decisions are pure functions; IO is a thin layer.** A flow decision (may this start, is this
   clean, may this push) lives in a function that takes data and injected callables and is unit
   tested without git, network or a model.
3. **Standard library only in `harness/`.** A third-party tool or package is a plugin
   (`harness/plugins/<seam>/`), resolved lazily through `harness.core.plugins`; its dependencies
   never become core dependencies.
4. **Configuration is registered.** Every value a deployment may change is a `Key` in
   `harness/core/config.py` (name, default, help, example); `.env.example` is regenerated from it;
   nothing outside that module reads `os.environ` (both are tests).
5. **Every failure direction is a decision, written down.** Infrastructure that cannot judge
   fails open with a trace line *only* where blocking would deadlock innocent work (command
   gates, read gate); anything guarding what leaves the machine fails **closed** (leak gate,
   pre-push, release tags). The module docstring says which and why.
6. **No escape hatches.** No env var or flag that skips a gate; an opt-out becomes the default
   path. The in-repo leak allowlist exempts built-in *shapes* only, never denylist terms.
7. **Bounded loops.** Every wait has a counter and ends in a human (`needs_human`); nothing merges.

## 2. Tests

- Every behaviour change comes with a test; the suite stays offline and fast.
- A new guard is proven: put the bug back, watch the test go red, then fix.
- Secret- or private-shaped test samples are **built at runtime** (`"AKIA" + "Q" * 16`), never
  written literally — see `docs/pitfalls/push-gates/secret-shaped-samples-are-built-at-runtime.md`.
- Integration tests build throwaway git repos under `tmp_path`; they never touch this checkout's
  git config or the developer's real private files (`tests/conftest.py` clears `HARNESS_*`).
- Tests that assert literal status strings stay literal (an accidental constant edit must go red).

## 3. Docs

- Behaviour change => the area design doc (`docs/design/<area>.md`) changes in the same commit.
- New file => a route in `devtools/lib/kb.py` (`devtools/kb check` / `tests/test_kb.py`).
- Module docstrings state the incident or reason, the invariant, and the failure direction.
- A generic pitfall => `docs/pitfalls/<area>/<topic>.md`, linked from the area doc, plus a test
  that would go red if the pitfall came back.

## 4. Commits, pushes, releases

- `git add <explicit paths>`; never `-a` / `-A`, never `--no-verify`, never redirect hooks.
- Commit messages in English, describing the change; no internal ids or automation identities.
- Push `HEAD:main` only (no work branches on the public remote); verify it landed.
- Release: `CHANGELOG.md` gets `## X.Y.Z` (what changed, what callers must do) and
  `harness/__init__.py::__version__ = "X.Y.Z"`; push `main` first, then the tag `vX.Y.Z`
  (the pre-push gate refuses a tag that does not match, or is not on the remote `main` yet).

## 5. Definition of done

- [ ] full suite green: `.venv/bin/python -m pytest -q -n 4`
- [ ] `devtools/kb check` clean; `.env.example` regenerated if config changed
- [ ] design doc updated for behaviour changes; pitfall card + red-able test for new lessons
- [ ] own diff re-read against rule 1.1 (`git log -p origin/main..HEAD`)
- [ ] pushed through the hooks, landing verified; release tagged only when asked or when callers need it
