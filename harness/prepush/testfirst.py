"""``python -m harness push [git push arguments]`` — run the tests *before* git opens the connection.

``git push`` connects first and runs the pre-push hook second. A full suite that outlasts the
remote's idle timeout gets the connection closed under it: green tests, rc 141, nothing pushed
(``prepush/pushfailure.py``). This command reorders the work without changing what is tested:

1. ``--help`` anywhere -> print usage; no connection, no tests;
2. resolve the commit the push sends (``pushfailure.source_rev``) and, when the remote branch can
   be named, read its tip: a remote that has moved past us dooms the push, so say so before
   spending a full run (``pushfailure.remote_verdict``);
3. if the receipts (``prepush/receipt.py``) say the hook would run the **full** suite, run it now,
   under the same per-repository test lock and with the same scope logic the hook uses
   (``run.test_one``), recording the receipt. Red -> stop, nothing is pushed;
4. ``git push <arguments>``: the hook runs the leak gate, release tags, push holds and — thanks to
   the fresh receipt — only the guard suite, so the connection is never idle for long;
5. on failure, classify it; a remote hang-up is retried once (the receipt makes the retry quick);
   other failures get the matching next step and git's rejection lines replayed.

Before any test runs it also checks the push holds (``prepush/holdcli.py``) for the refs it is
about to send: a held commit refuses the push anyway, so finding out after a full run wastes it.
A forced push skips step 2 (the remote being ahead is then intended).

This adds no way to skip anything: arguments that would skip the hook (``--no-verify`` and its
prefixes) and an environment that disables or redirects hooks (``gatebypass.env_bypasses``:
``HUSKY=0``, ``GIT_CONFIG_*`` setting ``core.hooksPath`` …, inline or exported) are refused, and
the hook still decides and runs everything it always runs. The bash gate judges
``python -m harness push …`` like ``git push …`` (``gates/gatebypass.py``).
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import List

from ..core import config as C
from ..gates import gatebypass
from . import holdcli as HC
from . import pushfailure as F
from . import receipt as R
from . import run as RUN

USAGE = """usage: python -m harness push [git push arguments]

Runs the full test suite before git connects (when the hook would run it), records the receipt,
then runs `git push` with your arguments; the pre-push hook then only needs the guard suite.
Exit codes: git's; 1 when the tests are red, a commit is held, or the remote has moved ahead
(nothing pushed); 2 for arguments that would skip the hook (--no-verify).
"""


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, errors="replace")


LS_REMOTE_TIMEOUT_S = 60          # a dead remote must not hang the push before any test runs
ZERO = "0" * 40


def _remote_tip(repo: str, remote: str, branch: str):
    if not remote or not branch:
        return None
    try:
        p = subprocess.run(["git", "ls-remote", remote, "refs/heads/" + branch], cwd=repo,
                           capture_output=True, text=True, errors="replace", timeout=LS_REMOTE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None
    if p.returncode != 0:
        return None
    return p.stdout.split()[0] if p.stdout.strip() else ""


def push(repo: str, args: List[str]) -> int:
    skip = [a for a in args if gatebypass.is_no_verify("push", a)]
    if skip:
        sys.stderr.write("push: %s would skip the pre-push hook; refused (fix what the hook reports "
                         "instead)\n" % " ".join(skip))
        return 2
    env_bad = gatebypass.env_bypasses(C.child_env())
    if env_bad:
        sys.stderr.write("push: the environment disables or redirects git hooks (%s); refused - unset it "
                         "and push again\n" % ", ".join(env_bad))
        return 2
    rev = F.source_rev(args)
    remote, _ = F.split_push_args(args)
    current = _git(repo, "symbolic-ref", "--quiet", "--short", "HEAD").stdout.strip()
    branch = F.dest_branch(args, current)
    sha = _git(repo, "rev-parse", "--verify", "--quiet", rev + "^{commit}").stdout.strip() if rev else ""
    if sha:
        tip = _remote_tip(repo, remote or "origin", branch)
        refs = "%s %s refs/heads/%s %s\n" % (rev, sha, branch or "HEAD", tip or ZERO)
        if HC.gate(repo, refs, remote or "origin") != 0:
            sys.stderr.write("push: held commit(s) in this push; no tests were run and nothing was pushed.\n")
            return 1
        anc = RUN._is_ancestor(repo)
        have = (lambda s: _git(repo, "cat-file", "-e", s).returncode == 0)
        if not F.is_forced(args) and \
                F.remote_verdict(tip, sha, have_object=have, is_ancestor=anc) == F.REMOTE_AHEAD:
            sys.stderr.write("push: %s/%s has moved past %s (to %s) - this push would be rejected, so no "
                             "tests were run and nothing was pushed.\n  %s\n"
                             % (remote or "origin", branch, sha[:12], (tip or "")[:12],
                                F.advice(F.KIND_REF_RACE, remote=remote, branch=branch, receipt_ready=False)))
            return 1

        def prerun(ledger: str) -> int:
            cfg = RUN.load_config(repo, sha)
            d = R.decide(sha, R.load(ledger), host=os.uname().nodename, is_ancestor=anc,
                         changed_since=RUN._changed(repo), cheap_globs=cfg["cheap_globs"])
            if d.scope != R.FULL:
                sys.stderr.write("push: the hook will only need the %s suite (%s); no pre-run\n" % (d.scope, d.reason))
                return 0
            sys.stderr.write("push: running the full suite before connecting (%s)\n" % d.reason)
            return RUN.test_one(repo, sha, cfg, ledger)
        rc = RUN.with_test_lock(repo, prerun)
        if rc != 0:
            sys.stderr.write("push: tests are red; nothing was pushed. Fix them, then push again.\n")
            return 1
    out, rc = "", 1
    for attempt in (1, 2):
        rc, out = _git_push(repo, args)
        kind = F.classify(rc, out)
        if kind == F.KIND_OK:
            return 0
        if kind == F.KIND_REMOTE_CLOSED and attempt == 1 and sha:
            sys.stderr.write("push: the remote closed the connection; the receipt is recorded, retrying once\n")
            continue
        break
    lines = F.rejection_lines(out)
    if lines:
        sys.stderr.write("push: git said:\n  " + "\n  ".join(lines) + "\n")
    sys.stderr.write("push: %s\n" % F.advice(kind, remote=remote, branch=branch, receipt_ready=bool(sha)))
    return F.normalize_rc(rc) or 1


def _git_push(repo: str, args: List[str]):
    """``git push`` with its stderr streamed through (the hook's progress stays visible) and kept
    (the tail is classified and the rejection lines replayed). -> (rc, stderr text)."""
    proc = subprocess.Popen(["git", "push", *args], cwd=repo, stderr=subprocess.PIPE, text=True,
                            errors="replace")
    kept: List[str] = []
    assert proc.stderr is not None
    for line in proc.stderr:
        sys.stderr.write(line)
        kept.append(line)
        if len(kept) > 4000:
            del kept[:1000]
    return proc.wait(), "".join(kept)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if F.wants_help(args):
        sys.stdout.write(USAGE)
        return 0
    repo = _git(".", "rev-parse", "--show-toplevel").stdout.strip()
    if not repo:
        sys.stderr.write("push: not inside a git repository\n")
        return 2
    return push(repo, args)


if __name__ == "__main__":
    sys.exit(main())
