# push-gates — leak gate, pre-push, release tags, CI

## 1. Order on `git push` (`githooks/pre-push` -> `harness/prepush/run.py`)

1. drain git's ref list from stdin (`trap '' PIPE`; the hook is POSIX `/bin/sh`, so `BASH_ENV`
   is never sourced); run **the harness next to the hook** with the checkout's `.venv` (else
   `python3`) in isolated mode (`-I`: no `PYTHON*` variables, no user site, no current directory —
   a `harness/` package in the pushed repository or a `sitecustomize.py` on the caller's
   `PYTHONPATH` never runs); clear `PYTHONPATH`, `PYTHONHOME`, `PYTHONSTARTUP` and friends for the
   test run; prove the interpreter can import pytest. `pre-commit` / `commit-msg` run their
   harness the same way (no pytest check: they need none);
2. parse the ref list on ASCII spaces only; a line that does not parse blocks; an all-zero local
   object id (SHA-1 or SHA-256) is a deletion;
3. **leak gate** on the pushed content (`leakguard.hook.gate_push`) — nothing is tested while the
   push would leak;
4. **release tags**: every pushed `refs/tags/*` must pass `prepush/release.py`;
5. **push holds** (§6): no held commit leaves with this push;
6. tests on the exact pushed commit (throwaway worktree `<tmp>/prepush-<pid>-…/tree` if HEAD
   differs or is dirty), scope from receipts (`prepush/receipt.py`), serialised per repository
   (`HARNESS_PREPUSH_LOCK_TIMEOUT_S`); worktrees left by a killed run are reaped first (§9).
   The test commands and release keys come from `.harness/prepush.json` **as committed in the
   pushed commit** — an uncommitted edit cannot change what a push runs. The test run gets the
   environment without the repository-locating `GIT_*` variables git exported to the hook
   (`git rev-parse --local-env-vars`; see the pitfall below).

Any step that cannot judge blocks. There is no environment variable that skips any of it.

## 2. Leak gate (`harness/leakguard/`)

**When**: `pre-commit` (staged added lines + staged file names), `commit-msg` (message without
git's `#` lines), `pre-push` (below), CI.

**What a push scans** (`gitscan.scan_push`), per pushed ref:
- the remote ref name (a work-branch name can leak too);
- every annotated tag message along the tag chain (nested tags included);
- the **full tree** of the pushed commit: every blob and every path (submodule paths included) —
  so content committed before the gate existed is judged too;
- every commit the destination does not have: not reachable from what the remote reported for that ref
  (git's pre-push stdin), or, for a new ref, from the branches the push address reports when asked
  (`published_heads`). Remote-tracking refs are *not* trusted — they are local and movable. No answer, or
  an address git would rewrite (`url.*.insteadOf`, maybe a private mirror) = the whole history is judged.
  Without the question, one old commit that is public anyway would block every new branch.
  Per commit: message, author and committer identity, the other commit headers, added / renamed file
  names, added lines (first-parent diff for merges) — so something added and removed
  inside the push is still caught. Identity values exempt from the built-in shapes (exact whole
  values, identity lines only): the pusher's `user.name` / `user.email` from the config *files*
  (not `git -c`). CI has no configured identity, so this repository's published author email is
  a literal in the allowlist, and so is the address GitHub puts on commits it makes itself (merge button,
  pull request test merges). Any other identity is judged — e.g. commits cherry-picked from a private
  repository keep their original authors — and a private term blocks in every identity, the own
  one included (exemptions never reach the denylist). Text after the `<email>` other than the
  timestamp is scanned as a header.

**Git shows the scanner what `git push` sends**: replace refs are ignored
(`--no-replace-objects`, `GIT_NO_REPLACE_OBJECTS=1`); a grafts file blocks (`info/grafts` or
`GIT_GRAFT_FILE` — the variable is kept, since push honours it too); per-invocation config
(`git -c …`, `GIT_CONFIG_PARAMETERS`, `GIT_CONFIG_KEY_<n>`) is not passed to the scanner's git
calls; commits are read with plumbing (`cat-file commit`, `diff-tree --root`) that
`log.showRoot`, `i18n.logOutputEncoding`, `diff.noprefix` and friends do not change; a commit
message with a declared `encoding` is judged in both readings.

**Nothing is skipped as "binary"**: blobs are decoded leniently and scanned; text with NUL bytes
(binary, UTF-16) is scanned a second time with the NULs removed; diffs run with
`--text --no-textconv --no-ext-diff`, so `.gitattributes` (`-diff`, `binary`, textconv drivers)
cannot hide added lines; non-ASCII file names are read unescaped (`core.quotePath=false`). A blob
over `MAX_BLOB` blocks the push (cannot judge). In a diff, `---` / `+++` are headers only before
the first hunk — an added line `+++ x` is content.

**Rules**:
- built-in shapes (`rules.py`): secrets (key blocks, cloud / VCS / model-vendor / chat tokens,
  JWTs, webhook URLs, credential assignments, credentials in URLs), private IPv4 / ULA IPv6 /
  tailnet host names, personal email addresses, home-directory paths.
  Placeholders are exempt by shape (`example.com`, `*.test`, `sk-test-…`, documentation IP ranges
  `192.0.2.0/24` etc., `/Users/you`) — see the module docstring. **No vendor-specific id or
  domain shapes** (chat-tool user / group / document ids, tenant domains): a public rule naming a
  vendor tells everyone which tools the deployment uses. Those shapes go into the private
  denylist as `re:` entries (lock: `test_builtin_rules_are_vendor_neutral`);
- the **private denylist** (`denylist.py`): plain terms (case-insensitive, letters/digits may not
  touch them; `_ - / .` are boundaries), `cs:` case-sensitive terms, `re:` regexes. The file lives
  outside the repo (`HARNESS_LEAK_DENYLIST`, default `$HARNESS_PRIVATE_DIR/leak-denylist.txt`);
  the repo ships only the empty template `examples/private/leak-denylist.txt`. Missing file, bad
  regex, a non-regular file (`/dev/null`) or a file inside any git work tree = blocked; an empty
  file = "nothing private". Plain terms also match camelCase parts (`AcmeClient`, `myAcmeThing`).
  `HARNESS_LEAK_DENYLIST` and `HARNESS_PRIVATE_DIR` are read from the process environment only (an
  agent-writable `.env` in the checkout cannot redirect them), and the bash gate refuses setting
  them inline on a commit or push.

**Allowlist** (`.harness/leakscan.json`, `{"allow": ["literal value", …]}`): each entry exempts
exactly that flagged text from the built-in shapes (literals, not regexes — one `"."` must not
switch every rule off). Hooks read the version **committed in what they judge** (the pushed
commit, the index), never the working tree. It never exempts a denylist term, and the file is
itself scanned — writing a private term into it is a finding.

**Output** names where, line, rule and a masked excerpt (`abc… (N chars)`); denylist hits name the
denylist line, not the term. Locations are redacted the same way (a file named after a private
term is printed masked; overlapping matches are masked as one span), and denylist errors never
quote an entry. Logs and CI output are public.

**Examples in public text** use obviously fictional or generic words (`acme`, `Swift`, `my-bot`,
`example.com`): short names that are also everyday words are exactly what private denylists hold,
and an example chosen "at random" can be a real colleague's name. When the gate flags an example,
change the example; do not rephrase around the gate.

Known limits (by design, documented):
- `commit-msg` drops lines starting with `#` even under `--cleanup=verbatim` or a different
  `core.commentChar` (the push scan still reads the stored message);
- "nothing is skipped" means every blob is *read*: content inside compressed or encoded containers
  (zip, gzip, base64, images) is not decoded, and in UTF-16 text only ASCII survives the NUL-strip
  pass (a non-ASCII denylist term in UTF-16 is not found). Keep such files out, or review them;
- the hooks trust the checkout's `.venv` and the `git` on `PATH` (with no `.venv`, `python3` from
  `PATH`): whoever can rewrite those can bypass any local hook. CI is the backstop;
- push holds compute patch ids over the whole diff of the pushed range in memory (a large binary
  costs several times its size while the hook runs);
- the CI gitleaks action is pinned by SHA — the object id of its `v2` tag, which points at commit
  `ff98106e` (v2.3.9); an object id covers what it points at, so a moved tag cannot change what CI
  runs. Updating it is a deliberate edit of `.github/workflows/ci.yml`;
- the bash gate refuses `HARNESS_LEAK_DENYLIST=…` on a commit / push command line, but a value
  exported earlier in the shell (or in a profile) is honoured: that is where the real value lives;
- `user.name` / `user.email` set in the repository's own config also count as "own": the identity
  exemption trusts the config files (it ignores `git -c`; the bash gate refuses
  `GIT_CONFIG_GLOBAL` / `GIT_CONFIG_SYSTEM` on a commit / push);
- the gate judges shapes and the names it was given, not meaning — the reviewer still reads.

**CI** (`.github/workflows/ci.yml`): gitleaks over the full history, then
`python -m harness leak-scan --builtin-only --tree HEAD --commits HEAD` (allowlist from `HEAD`). CI never has the private denylist; `--builtin-only` exists for
that and is not used by any hook.

## 3. Split classifier (`leakguard/classify.py`, `python -m harness split-classify`)

For planning which files of a private repository can become public. Ordered `{glob, category,
why}` rules (first match wins, `core.pathglob`); every tracked file must match (`unclassified`),
every rule must match a file (`dead-rule`), categories must be declared (`unknown-category`).
Each file's leak hits (built-in + denylist) are counted so "public candidate with N hits" shows
the rewrite work. The table records the commit it was computed at; `--check TABLE` recomputes at
that commit and reports `stale-table` when the file differs — the table is reproducible, never
hand-edited. Rules and table stay private (file names can be private); template:
`examples/private/split-rules.example.json`.

Known limit: a file whose content is not read (over the blob size limit, unreadable) is counted
with the hits of its *path* only, so its row can show `0` hits without having been scanned.
Treat large files in a "public" category as unreviewed until someone reads them.

## 4. Receipt-scoped tests and starvation

See the docstrings of `prepush/receipt.py` (newest green full-suite receipt on this host that is an
ancestor, red veto, cheap paths from `.harness/prepush.json`) and `prepush/starvation.py`.

## 5. Release tags (`prepush/release.py`)

A pushed tag must be `vX.Y.Z`; at the tagged commit the version file must hold exactly one plain
`__version__ = "X.Y.Z"` line and `CHANGELOG.md` must have `## X.Y.Z`; the commit must already be on
`main` at the **push URL** git hands the hook (`git ls-remote`; unknown locally = fetch first). Keys in `.harness/prepush.json`: `version_file`,
`changelog`, `release_branch`. `cheap_globs` there are path globs (`core/pathglob`).

## 6. Push holds (`prepush/holds.py`, `prepush/holdcli.py`)

"Do not push this commit yet" as a ledger, not a promise: on a shared branch `git push` sends the
branch, so another agent's push carries your held commit. `python -m harness hold add <rev>
--reason "…"` / `release` / `list` / `log`; the ledger is `<git-common-dir>/harness-push-holds.jsonl`
(outside the work tree, shared by every linked worktree, append-only, last record per sha wins).
The pre-push gate blocks when a held commit is in the range a ref sends *anew* (`remote..local`; a
remote side that already has it sends nothing new), names who held it and why, and offers the two
ways out: release with a reason (recorded under your name) or push up to the newest commit that
contains no hold (all holds checked together). Fails closed: an unreadable ledger line or an
undecidable ancestry blocks.

Rewritten history (`commit --amend`, `rebase`, `pull --rebase`, `cherry-pick`) carries the held
change under a new sha, which no ancestry test sees. A hold therefore records the commit's `git
patch-id --stable`, and the gate also compares it with the patch ids of the commits each ref sends
(`remote..local`; for a new branch, `local --not --remotes`; at most `holdcli.PATCH_ID_MAX_COMMITS`
per range — a larger range cannot be judged and blocks): the same change under another sha is
blocked and the message names the new sha. Patch ids that cannot be computed block. The diff options
are pinned (`holdcli.PATCH_DIFF_OPTS` and `PATCH_GIT_CONFIG`: prefixes, renames, algorithm, context,
textconv, binary attributes, root commits, path quoting; the diff is handled as bytes, so binary
content never breaks the comparison), so a hold and a push under different git configurations agree.
A hold recorded without a patch id gets one computed at push time while its commit still exists.
Still escaping: the held change squashed or edited together with other changes, and merge commits
(no patch id — `hold add` says the hold matches that sha only; a merge is asked for its parents
first, never answered with an ancestor's patch). A hold whose commit no longer exists here and whose
change is not in the push is reported stale; `release` accepts its full sha or a unique prefix (7+
characters) of it.

## 7. Test-first push (`prepush/testfirst.py`, `prepush/pushfailure.py`)

`git push` connects first and runs the hook second; a full suite longer than the remote's idle
timeout gets the connection closed under it (green tests, rc 141, nothing pushed). `python -m
harness push [git push args]` runs the full suite **before** connecting when the receipts say the
hook would (same lock, same `run.test_one`, receipt recorded), then pushes; the hook still runs
everything it always runs, now only needing the guard suite. Arguments that would skip the hook
(`--no-verify` and its prefixes) and an environment that disables or redirects hooks
(`gatebypass.env_bypasses`: `HUSKY=0`, `GIT_CONFIG_*` setting `core.hooksPath` …, inline or
exported) are refused (rc 2), and the bash gate judges the command like `git push` (`gates.md` §1).
Before the run it checks the push holds for the ref it is about to send (a held commit refuses the
push anyway — find out before the tests, not after) and reads the remote branch tip (`ls-remote`, at
most `LS_REMOTE_TIMEOUT_S`; a timeout = unknown): a remote that moved past the pushed commit dooms
the push, so it says so without testing — except for a forced push (`-f`, `--force`,
`--force-with-lease…`, `+refspec`), where that is intended. Failures are classified
(`pushfailure.classify`): `ref-race` (checked first — the remote answered), `remote-closed` (retried
once; the receipt makes it quick), `other`; git's rejection lines are replayed. The advice for a
race is *merge*, not rebase (a new sha voids the receipt). `--help` anywhere never connects.

## 8. Branch check (`prepush/branchcheck.py`)

Before an automated push of branch `B` from a work tree, `HEAD` must be `B` (kinds `ok`,
`protected` — `HARNESS_PROTECTED_BRANCHES`, `detached`, `other`, `unknown`; only `ok` may push).
"Has the work landed?" is a separate fact about the remote and must not depend on where the work
tree is checked out — ask the branch check only on the path that really pushes.
`python -m harness branch-check <repo> <branch>`.

## 9. Reaping killed test worktrees (`prepush/probetree.py`)

`SIGKILL` skips the `finally` that removes the throwaway test worktree, and `git worktree prune`
does not clean entries whose directory still exists. Before each test run the gate removes a
worktree only when its parent is named `prepush-<pid>-…`, that pid is certainly dead, it is older
than 10 minutes and it is registered in this repository. Never blocks a push.

## 10. Has it landed? (`prepush/landed.py`, `python -m harness landed`)

Not a gate but the check behind any claim of "done": after a fresh fetch, does the remote branch contain
the commit, or the same patch under another id (rebase, reworded message)? Exit 0 / 1 / 2 = yes / no /
cannot tell; a failed fetch is always "cannot tell". Subject and author time are not evidence, because an
amend keeps them.

## Pitfalls

- [secret-shaped-samples-are-built-at-runtime.md](../pitfalls/push-gates/secret-shaped-samples-are-built-at-runtime.md)
- [hook-git-env-reaches-test-repos.md](../pitfalls/push-gates/hook-git-env-reaches-test-repos.md)
