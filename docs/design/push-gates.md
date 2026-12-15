# push-gates — leak gate, pre-push, release tags, CI

## 1. Order on `git push` (`githooks/pre-push` -> `harness/prepush/run.py`)

1. drain git's ref list from stdin (`trap '' PIPE`), prove the interpreter is a Python with pytest;
2. **leak gate** on the pushed content (`leakguard.hook.gate_push`) — nothing is tested while the
   push would leak;
3. **release tags**: every pushed `refs/tags/*` must pass `prepush/release.py`;
4. tests on the exact pushed commit (throwaway worktree if HEAD differs or is dirty), scope from
   receipts (`prepush/receipt.py`), serialised per machine (`HARNESS_PREPUSH_LOCK_TIMEOUT_S`).

Any step that cannot judge blocks. There is no environment variable that skips any of it.

## 2. Leak gate (`harness/leakguard/`)

**When**: `pre-commit` (staged added lines + staged file names), `commit-msg` (message without
git's `#` lines), `pre-push` (below), CI.

**What a push scans** (`gitscan.scan_push`), per pushed ref:
- the remote ref name (a work-branch name can leak too);
- annotated tag messages;
- the **full tree** of the pushed commit: every text blob and every path — so content committed
  before the gate existed is judged too;
- every commit the remote does not have yet: message, added / renamed file names, added lines
  (first-parent diff for merges) — so something added and removed inside the push is still caught.

**Rules**:
- built-in shapes (`rules.py`): secrets (key blocks, cloud / VCS / model-vendor / chat tokens,
  JWTs, webhook URLs, credential assignments, credentials in URLs), private IPv4 / ULA IPv6 /
  tailnet host names, personal email addresses, chat-tool id shapes, home-directory paths.
  Placeholders are exempt by shape (`example.com`, `*.test`, `sk-test-…`, documentation IP ranges
  `192.0.2.0/24` etc., `/Users/you`) — see the module docstring;
- the **private denylist** (`denylist.py`): plain terms (case-insensitive, letters/digits may not
  touch them; `_ - / .` are boundaries), `cs:` case-sensitive terms, `re:` regexes. The file lives
  outside the repo (`HARNESS_LEAK_DENYLIST`, default `$HARNESS_PRIVATE_DIR/leak-denylist.txt`);
  the repo ships only the empty template `examples/private/leak-denylist.txt`. Missing file or bad
  regex = blocked; an empty file = "nothing private".

**Allowlist** (`.harness/leakscan.json`, `{"allow": [regex, …]}`): exempts built-in shape matches
whose text matches one of the regexes. It never exempts a denylist term, and the file is itself
scanned — writing a private term into it is a finding.

**Output** names where, line, rule and a masked excerpt (`abc… (N chars)`); denylist hits name the
denylist line, not the term. The value itself is never printed (logs and CI output are public).

**CI** (`.github/workflows/ci.yml`): gitleaks over the full history, then
`python -m harness leak-scan --builtin-only --tree HEAD --commits HEAD`. CI never has the private
denylist; `--builtin-only` exists for that and is not used by any hook.

## 3. Split classifier (`leakguard/classify.py`, `python -m harness split-classify`)

For planning which files of a private repository can become public. Ordered `{glob, category,
why}` rules (first match wins, `core.pathglob`); every tracked file must match (`unclassified`),
every rule must match a file (`dead-rule`), categories must be declared (`unknown-category`).
Each file's leak hits (built-in + denylist) are counted so "public candidate with N hits" shows
the rewrite work. The table records the commit it was computed at; `--check TABLE` recomputes at
that commit and reports `stale-table` when the file differs — the table is reproducible, never
hand-edited. Rules and table stay private (file names can be private); template:
`examples/private/split-rules.example.json`.

## 4. Receipt-scoped tests and starvation

See the docstrings of `prepush/receipt.py` (newest green full-suite receipt on this host that is an
ancestor, red veto, cheap paths from `.harness/prepush.json`) and `prepush/starvation.py`.

## 5. Release tags (`prepush/release.py`)

A pushed tag must be `vX.Y.Z`; at the tagged commit `__version__` must equal `X.Y.Z` and
`CHANGELOG.md` must have `## X.Y.Z`; the commit must already be on the remote `main`
(`git ls-remote`; unknown locally = fetch first). Keys in `.harness/prepush.json`: `version_file`,
`changelog`, `release_branch`.

## Pitfalls

- [secret-shaped-samples-are-built-at-runtime.md](../pitfalls/push-gates/secret-shaped-samples-are-built-at-runtime.md)
- [doc-examples-can-collide-with-private-terms.md](../pitfalls/push-gates/doc-examples-can-collide-with-private-terms.md)
