# Changelog

## Unreleased

Layout and safety groundwork for publishing more of the harness. **Breaking for importers**: module
paths changed, and a few behaviours changed with them (listed below: configuration-driven defaults,
a required code-host login, a renamed environment key, path-glob semantics for `cheap_globs`).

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
- **Leak gate**: `harness.leakguard` — built-in shapes + private denylist (outside the repo), on
  pre-commit, commit-msg and pre-push (full pushed tree + every new commit), CI with gitleaks.
  A missing denylist blocks commits and pushes: create it from `examples/private/leak-denylist.txt`.
- **`cheap_globs`** in `.harness/prepush.json` are path globs now (`*` stays inside one directory,
  `**` spans directories); the defaults are `docs/**` and `**/*.md`.
- **Release tags** checked on push (`vX.Y.Z` = `__version__`, changelog heading, on remote main).
- **Gates**: `git config core.hooksPath <other>` / `--unset` is a hook bypass; new generic read gate
  `harness.gates.readgate`.
- **Split classifier**: `python -m harness split-classify` (first-match rules, leak-hit counts,
  reproducible table).
- **Dev contract**: `AGENTS.md`, `REVIEW_GUIDE.md`, `docs/` knowledge base, `devtools/setup-dev`,
  `devtools/hooks/{run,read_gate.py,bash_gate.py}`, `devtools/kb`, `.claude/settings.json`,
  `pyproject.toml`.

## 0.1.0

Initial public snapshot.
