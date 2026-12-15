"""Pre-push gate (called by ``githooks/pre-push`` with git's ref lines on stdin, remote name in argv).

0. **Leak gate first** (:func:`harness.leakguard.hook.gate_push`): nothing is tested — let alone
   pushed — while the pushed content contains a secret or a private term.
   **Release tags** (``refs/tags/…``) are checked by :mod:`harness.prepush.release`.
   **Push holds** (:mod:`harness.prepush.holds`): a commit someone marked "do not push yet" does not
   leave with somebody else's push.
1. Parse the refs (a line that does not parse blocks); deletions push no content and need no tests.
   Release tags are checked against the push URL git hands the hook, not the fetch URL.
2. Serialize with other pushes of this repository (one flock in the git common dir, shared by its
   linked worktrees; waiting prints who/how long;
   ``HARNESS_PREPUSH_LOCK_TIMEOUT_S``).
3. Test **the tree being pushed** — if it is not the clean HEAD, check it out into a throwaway
   ``git worktree`` first (``<tmp>/prepush-<pid>-…/tree``; a killed hook's leftovers are reaped by
   :mod:`harness.prepush.probetree` on the next push). Testing the working copy instead of the pushed commit is how
   "it passed locally" ships a broken commit.
4. Choose the scope via :mod:`harness.prepush.receipt`, run (without the repository-locating
   ``GIT_*`` variables git exported to the hook: :func:`test_env`), record the receipt (red too).
5. On failure, check the output for the resource-starvation fingerprint so an agent does not
   "fix" healthy code.

Config: ``.harness/prepush.json`` **as committed in the pushed commit**, e.g.::

    {"full":  ["{python}", "-m", "pytest", "-q"],
     "guard": ["{python}", "-m", "pytest", "-q", "-m", "guard"],
     "cheap_globs": ["docs/**", "**/*.md"]}

There is intentionally no environment variable that skips this gate.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from typing import List, Optional

from ..core import config as C
from ..core import flockwait
from ..leakguard import gitscan as leakscan
from ..leakguard import hook as leakhook
from . import holdcli, probetree
from . import receipt as R
from . import release, starvation

DEFAULT_CONFIG = {
    "full": ["{python}", "-m", "pytest", "-q"],
    "guard": ["{python}", "-m", "pytest", "-q", "-m", "guard"],
    "cheap_globs": ["docs/**", "**/*.md"],
}


def git(*args: str, cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, errors="replace")


def parse_refs(text: str) -> List[str]:
    """Local shas that carry content (deletions have an all-zero local sha). The line format is
    judged by :func:`harness.leakguard.gitscan.parse_refs` (raises ``ValueError`` -> block)."""
    shas: List[str] = []
    for _, local_sha, _, _ in leakscan.parse_refs(text):
        if not leakscan.is_zero(local_sha) and local_sha not in shas:
            shas.append(local_sha)
    return shas


CONFIG_FILE = ".harness/prepush.json"


def load_config(repo: str, rev: Optional[str] = None) -> dict:
    """Defaults updated by ``.harness/prepush.json`` — as committed at ``rev`` when given (the
    pushed commit: an uncommitted edit of the test command must not decide what a push runs),
    else from the working tree."""
    cfg = dict(DEFAULT_CONFIG)
    if rev:
        p = subprocess.run(["git", "--no-replace-objects", "cat-file", "blob", "%s:%s" % (rev, CONFIG_FILE)],
                           cwd=repo, capture_output=True, text=True, errors="replace")
        if p.returncode == 0:
            cfg.update(json.loads(p.stdout))
        return cfg
    try:
        with open(os.path.join(repo, CONFIG_FILE), encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    return cfg


def _argv(template: List[str]) -> List[str]:
    return [sys.executable if t == "{python}" else t for t in template]


def _is_ancestor(repo: str):
    def f(older: str, newer: str) -> bool:
        return older == newer or git("merge-base", "--is-ancestor", older, newer, cwd=repo).returncode == 0
    return f


def _changed(repo: str):
    def f(base: str, target: str) -> Optional[List[str]]:
        p = git("diff", "--name-only", base, target, cwd=repo)
        return [x for x in p.stdout.splitlines() if x] if p.returncode == 0 else None
    return f


#: Repository-locating variables git exports to hooks (``git rev-parse --local-env-vars``), used if
#: that command cannot run.
_LOCAL_GIT_ENV = ("GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
                  "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
                  "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX",
                  "GIT_SHALLOW_FILE", "GIT_COMMON_DIR")


def test_env() -> dict:
    """The environment for the test run: without the variables git exported to the hook that
    locate *this* repository. In a linked worktree ``GIT_DIR`` is absolute, so every ``git``
    command a test runs in its own temporary repository would otherwise act on the repository
    being pushed (its config, branch, index, refs)."""
    p = subprocess.run(["git", "rev-parse", "--local-env-vars"], capture_output=True, text=True)
    names = set(_LOCAL_GIT_ENV) | (set(p.stdout.split()) if p.returncode == 0 else set())
    return C.child_env(drop=tuple(sorted(names)))


test_env.__test__ = False   # a helper, not a pytest test


def _run_tests(argv: List[str], cwd: str) -> tuple:
    t0 = time.monotonic()
    p = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                       errors="replace", env=test_env())     # test output may hold any bytes
    sys.stderr.write(p.stdout[-20000:])
    return p.returncode, p.stdout, time.monotonic() - t0


def test_one(repo: str, sha: str, cfg: dict, ledger: str) -> int:
    receipts = R.load(ledger)
    host = os.uname().nodename
    d = R.decide(sha, receipts, host=host, is_ancestor=_is_ancestor(repo), changed_since=_changed(repo),
                 cheap_globs=cfg["cheap_globs"])
    sys.stderr.write("pre-push: %s -> %s suite (%s)\n" % (sha[:10], d.scope, d.reason))
    head = git("rev-parse", "HEAD", cwd=repo).stdout.strip()
    dirty = bool(git("status", "--porcelain", "--untracked-files=no", cwd=repo).stdout.strip())
    workdir, tmp = repo, None
    if head != sha or dirty:
        tmp = tempfile.mkdtemp(prefix=probetree.tmp_prefix(os.getpid()))
        wt = os.path.join(tmp, "tree")
        if git("worktree", "add", "--detach", wt, sha, cwd=repo).returncode != 0:
            sys.stderr.write("pre-push: cannot check out %s for testing -> blocked\n" % sha[:10])
            return 1
        workdir = wt
    try:
        rc, out, secs = _run_tests(_argv(cfg[d.scope]), workdir)
    finally:
        if tmp:
            git("worktree", "remove", "--force", os.path.join(tmp, "tree"), cwd=repo)
            shutil.rmtree(tmp, ignore_errors=True)
    R.append(ledger, R.new_receipt(sha, rc, d.scope, host=host))
    if rc != 0:
        diag = starvation.diagnose(out)
        if diag:
            sys.stderr.write(starvation.render(diag) + "\n")
        sys.stderr.write("pre-push: tests FAILED (rc=%d, %.0fs) -> push blocked. Fix the failure; "
                         "never skip the hook.\n" % (rc, secs))
    else:
        sys.stderr.write("pre-push: tests passed [%s] (%.0fs)\n" % (d.scope, secs))
    return rc


def _commit_of(repo: str, sha: str) -> str:
    return git("rev-parse", sha + "^{commit}", cwd=repo).stdout.strip() or sha


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    remote = args[0] if args else ""
    url = args[1] if len(args) > 1 else ""          # where the push goes (may differ from the fetch URL)
    refs = sys.stdin.read()
    repo = git("rev-parse", "--show-toplevel", cwd=os.getcwd()).stdout.strip()
    if not repo:
        sys.stderr.write("pre-push: cannot locate the repository -> blocked\n")
        return 1
    try:
        shas = parse_refs(refs)
    except ValueError as e:
        sys.stderr.write("pre-push: %s -> blocked (cannot judge = do not allow)\n" % e)
        return 1
    if not shas:
        sys.stderr.write("pre-push: nothing with content is being pushed; no tests needed\n")
        return 0
    rc = leakhook.gate_push(repo, refs, remote)
    if rc != 0:
        return rc
    for _, local_sha, remote_ref, _ in leakscan.parse_refs(refs):
        if not leakscan.is_zero(local_sha) and remote_ref.startswith("refs/tags/"):
            bad = release.check_tag(repo, remote_ref, local_sha, remote=url or remote,
                                    cfg=load_config(repo, _commit_of(repo, local_sha)))
            if bad:
                sys.stderr.write("pre-push: release tag %s refused:\n  - %s\n" % (remote_ref, "\n  - ".join(bad)))
                return 1
    if holdcli.gate(repo, refs, remote) != 0:
        return 1
    shas = list(dict.fromkeys(_commit_of(repo, s) for s in shas))

    def run_all(ledger: str) -> int:
        for sha in shas:
            rc = test_one(repo, sha, load_config(repo, sha), ledger)
            if rc != 0:
                return rc
        return 0
    return with_test_lock(repo, run_all)


def common_dir(repo: str) -> str:
    common = git("rev-parse", "--git-common-dir", cwd=repo).stdout.strip()
    return common if os.path.isabs(common) else os.path.join(repo, common)


def ledger_path(repo: str) -> str:
    return os.path.join(common_dir(repo), "harness-receipts.jsonl")


def with_test_lock(repo: str, fn) -> int:
    """Run ``fn(ledger_path)`` holding this repository's test lock (one test run per repository at a
    time; waiting prints progress; ``HARNESS_PREPUSH_LOCK_TIMEOUT_S``). Stale test worktrees of
    killed runs are reaped first (never blocking)."""
    common = common_dir(repo)
    fd = os.open(os.path.join(common, "harness-prepush.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    last = [0.0]

    def on_wait(waited: float) -> None:
        if waited - last[0] >= 30:
            last[0] = waited
            sys.stderr.write("pre-push: waiting for another push's test run (%.0fs)\n" % waited)

    try:
        flockwait.acquire(fd, timeout=C.load().int("HARNESS_PREPUSH_LOCK_TIMEOUT_S"), on_wait=on_wait)
        probetree.reap(repo, log=lambda line: sys.stderr.write(line + "\n"))
        return fn(os.path.join(common, "harness-receipts.jsonl"))
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
