# core — layout, configuration, plugins, state

## 1. Package layout

```
harness/
  core/        config registry, plugin resolution, statestore / atomicio / flockwait, ratelimit,
               cardid, pathglob, the IssueTracker seam
  dispatch/    AgentRunner seam + headless Claude Code runner; feature/ = design->plan->impl->review
  pods/        DAG scheduler over a pod fleet, shared occupancy verdict
  gates/       pure command verdicts + shell lexer + read gate
  hooks/       Claude Code PreToolUse wrappers around gates
  prepush/     pre-push gate: receipts / scope, release tags, starvation diagnosis
  leakguard/   leak gate (rules, denylist, scanner, git collection) + split classifier
  review/      CodeHost seam, review loop, arbiter
  models/      model-call fallback chain
  knowledge/   dedup (is this issue already filed?); planned: findings, knowledge cards, session search
  board/       reserved (card board, web view)
  plugins/     tracker/{local_json,github_issues}, codehost/{github,local_git}, notifier/basic, trust
commands/      reserved: generic workflow commands
examples/      quickstart/ (runnable without credentials), private/ (templates for private config)
```

`board/` holds only a docstring until its code is migrated; it exists so the
target layout is visible and new code has an obvious home. Plugins live inside the package
(`harness/plugins/`) rather than in a top-level `plugins/` so they import as `harness.plugins.*`
without a second, collision-prone top-level package name.

## 2. Configuration (`harness/core/config.py`)

- Every configurable value is a `Key(name, default, help, example, kind, env_only)` in `KEYS`.
  `Config.raw(name)` raises `KeyError` for unregistered names; typed getters (`int`, `float`,
  `path`, `paths`) raise `ValueError` naming the key.
- Sources: process environment > env file (`HARNESS_ENV_FILE`, else `.env` at the checkout root)
  > default. `env_only` keys come from the process environment only, never from an env file.
- Names are `HARNESS_*`, except values another program sets for the process (`C.FOREIGN`, e.g.
  `CLAUDE_CODE_ENTRYPOINT`); those are `env_only`.
- `.env.example` is generated: `python -m harness config --example > .env.example`. Tests fail if
  it drifts from `KEYS`, or if any module other than `config.py` reads `os.environ`.
- `python -m harness config` prints resolved values and where each came from, and lists unknown
  names found in the env file.
- `HARNESS_PRIVATE_DIR` is the home of deployment-private files (leak denylist, split rules);
  it must be outside every repository. It and `HARNESS_LEAK_DENYLIST` are `env_only`: a `.env`
  inside the checkout (which an agent can write) must not be able to redirect the leak gate.

## 3. Plugins (`harness/core/plugins.py`)

- A seam is a small `Protocol` in the core (`core.tracker.IssueTracker`,
  `review.codehost.CodeHost`). Built-in implementations are registered in `BUILTIN`
  (`seam -> name -> "module:attr"`); a deployment can also configure any `module:attr` spec.
- Resolution is lazy; an unknown name or broken spec raises `LookupError` naming the choices.
  There is no fallback to another plugin.
- Factories: `make_tracker(cfg)` (`HARNESS_TRACKER`, `HARNESS_TRACKER_FILE`), `make_codehost(cfg)`
  (`HARNESS_CODEHOST`, `HARNESS_CODEHOST_LOGIN`, `HARNESS_GH_BIN`). A third-party factory receives
  `cfg` if its signature takes a positional parameter (decided by signature, never by catching
  `TypeError`, which would hide the factory's own bugs).
- The `github` plugin refuses to start without a login: without it, the harness's own replies
  would be read back as reviewer feedback.

## 4. State files, card ids, globs

- `statestore.merge` is the only read-merge-write path for JSON state (flock with a bounded wait,
  `HARNESS_STATE_LOCK_TIMEOUT_S`; atomic publish). See the module docstrings of `statestore`,
  `atomicio`, `flockwait`.
- `cardid` is the single parser for card ids (`<n>`, `<n>-<k>`) and task branches.
- `pathglob` is the path-aware glob used by every "first matching rule wins" table: `*` never
  crosses `/`, `**` is whole segments.

- `knowledge/dedup.file_issue` is the way in for issues filed by agents: it adds to an open issue that is
  certainly the same (same `source` marker, same title, or one title containing the other without any
  disagreement) and creates one otherwise. Merging two different things is the expensive mistake, so
  every doubt means "new issue" plus `related`. It uses only the `IssueTracker` seam.

## 5. CLI (`python -m harness`)

`card`, `plan`, `check-cmd`, `explain-failure`, `leak-scan`, `split-classify`, `config`
(usage in `harness/__main__.py`); `push`, `hold`, `branch-check`, `landed`, `killtree`, `orphans`, `dispatch` are
delegated to their modules (`__main__.DELEGATED`), which parse their own arguments. `examples/quickstart/` shows the ones that need no credentials.

## Pitfalls

- [fnmatch-star-crosses-directories.md](../pitfalls/core/fnmatch-star-crosses-directories.md)
