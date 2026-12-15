"""Pre-push gate (called by ``githooks/pre-push`` with git's ref lines on stdin, remote name in argv).

0. **Leak gate first** (:func:`harness.leakguard.hook.gate_push`): nothing is tested — let alone
   pushed — while the pushed content contains a secret or a private term.
   **Release tags** (``refs/tags/…``) are checked by :mod:`harness.prepush.release`.
1. Parse the refs; deletions push no content and need no tests.
2. Serialize with other pushes on this machine (one flock; waiting prints who/how long;
   ``HARNESS_PREPUSH_LOCK_TIMEOUT_S``).
3. Test **the tree being pushed** — if it is not the clean HEAD, check it out into a throwaway
   ``git worktree`` first. Testing the working copy instead of the pushed commit is how
   "it passed locally" ships a broken commit.
4. Choose the scope via :mod:`harness.prepush.receipt`, run, record the receipt (red ones too).
5. On failure, check the output for the resource-starvation fingerprint so an agent does not
   "fix" healthy code.

Config: ``.harness/prepush.json`` in the repo root, e.g.::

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
from ..leakguard import hook as leakhook
from . import receipt as R
from . import release, starvation

ZERO = "0" * 40
DEFAULT_CONFIG = {
    "full": ["{python}", "-m", "pytest", "-q"],
    "guard": ["{python}", "-m", "pytest", "-q", "-m", "guard"],
    "cheap_globs": ["docs/**", "**/*.md"],
}


def git(*args: str, cwd: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def parse_refs(text: str) -> List[str]:
    """Local shas that carry content (deletions have an all-zero local sha)."""
    shas = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[1] != ZERO and parts[1] not in shas:
            shas.append(parts[1])
    return shas


def load_config(repo: str) -> dict:
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(os.path.join(repo, ".harness", "prepush.json"), encoding="utf-8") as f:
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


def _run_tests(argv: List[str], cwd: str) -> tuple:
    t0 = time.monotonic()
    p = subprocess.run(argv, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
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
        tmp = tempfile.mkdtemp(prefix="prepush-")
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
    refs = sys.stdin.read()
    repo = git("rev-parse", "--show-toplevel", cwd=os.getcwd()).stdout.strip()
    if not repo:
        sys.stderr.write("pre-push: cannot locate the repository -> blocked\n")
        return 1
    shas = parse_refs(refs)
    if not shas:
        sys.stderr.write("pre-push: nothing with content is being pushed; no tests needed\n")
        return 0
    rc = leakhook.gate_push(repo, refs, remote)
    if rc != 0:
        return rc
    cfg = load_config(repo)
    for line in refs.splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[1] != ZERO and parts[2].startswith("refs/tags/"):
            bad = release.check_tag(repo, parts[2], parts[1], remote=remote, cfg=cfg)
            if bad:
                sys.stderr.write("pre-push: release tag %s refused:\n  - %s\n" % (parts[2], "\n  - ".join(bad)))
                return 1
    shas = list(dict.fromkeys(_commit_of(repo, s) for s in shas))
    common = git("rev-parse", "--git-common-dir", cwd=repo).stdout.strip()
    common = common if os.path.isabs(common) else os.path.join(repo, common)
    ledger = os.path.join(common, "harness-receipts.jsonl")
    fd = os.open(os.path.join(common, "harness-prepush.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    last = [0.0]

    def on_wait(waited: float) -> None:
        if waited - last[0] >= 30:
            last[0] = waited
            sys.stderr.write("pre-push: waiting for another push's test run (%.0fs)\n" % waited)

    try:
        flockwait.acquire(fd, timeout=C.load().int("HARNESS_PREPUSH_LOCK_TIMEOUT_S"), on_wait=on_wait)
        for sha in shas:
            rc = test_one(repo, sha, cfg, ledger)
            if rc != 0:
                return rc
        return 0
    finally:
        os.close(fd)


if __name__ == "__main__":
    sys.exit(main())
