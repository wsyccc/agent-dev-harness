"""Is the work tree on the branch an automated push is about to push? (pure verdict + thin IO)

The incident: a watcher re-pushed "unpushed local work" of a registered ``(work tree, branch)``.
It compared the remote branch's sha with the local ``HEAD`` — and never asked which branch ``HEAD``
was on. The workspace had been reset to the protected main branch seconds after the registration,
so "local differs from remote" was always true, and the re-push (``git push`` without a refspec =
the *current* branch) targeted main. Every few minutes, for hours.

Rule: before an automated push of branch ``B`` from a work tree, ``HEAD`` must be ``B`` itself.
Anything else is structural, not a flake — do not push this round, tell a person:

========== ======================================================= ==========
kind        when                                                     may push
========== ======================================================= ==========
ok          ``HEAD`` is the wanted branch                            yes
protected   ``HEAD`` is a protected branch (``HARNESS_PROTECTED_     no
            BRANCHES``) — pushing now would push it
detached    ``HEAD`` is not on any branch                            no
other       ``HEAD`` is another branch                               no
unknown     the current branch could not be read                     no
========== ======================================================= ==========

"Has the work landed?" is a different question and must not depend on this one: whether the
wanted branch's tip is on the remote is a fact about the remote, wherever the work tree is
checked out. Ask this check only on the path that really pushes.
"""
from __future__ import annotations

import subprocess
from typing import Iterable, NamedTuple

OK, PROTECTED, DETACHED, OTHER, UNKNOWN = "ok", "protected", "detached", "other", "unknown"


class Verdict(NamedTuple):
    kind: str
    head: str
    want: str

    @property
    def may_push(self) -> bool:
        return self.kind == OK


def normalize(branch: str) -> str:
    b = (branch or "").strip()
    return b[len("refs/heads/"):] if b.startswith("refs/heads/") else b


def verdict(head_branch, want_branch: str, protected: Iterable[str]) -> Verdict:
    """``head_branch``: the current branch name, ``""`` = detached, ``None`` = could not be read."""
    want = normalize(want_branch)
    if head_branch is None:
        return Verdict(UNKNOWN, "", want)
    head = normalize(head_branch)
    if not head or head == "HEAD":
        return Verdict(DETACHED, "", want)
    if head == want and want not in set(protected):
        return Verdict(OK, head, want)
    if head in set(protected):
        return Verdict(PROTECTED, head, want)
    return Verdict(OTHER, head, want)


def explain(v: Verdict) -> str:
    if v.kind == OK:
        return "on %s" % v.want
    if v.kind == PROTECTED:
        return ("the work tree is on protected branch %s, not %s: pushing now would push %s. Do not push; "
                "check out %s (if it still exists locally) or ask a person." % (v.head, v.want, v.head, v.want))
    if v.kind == DETACHED:
        return "the work tree is not on a branch (detached HEAD); %s cannot be pushed from here" % v.want
    if v.kind == OTHER:
        return "the work tree is on %s, not %s; do not push from here" % (v.head, v.want)
    return "cannot read the current branch; do not push (cannot judge)"


def current_branch(repo: str, timeout: float = 30):
    """Current branch name, ``""`` when detached, ``None`` when git cannot tell."""
    try:
        p = subprocess.run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=repo,
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if p.returncode == 0:
        return p.stdout.strip()
    return "" if p.returncode == 1 else None


def main(argv=None) -> int:
    """``python -m harness branch-check <repo> <branch>``: exit 0 = may push, 1 = may not."""
    import sys  # noqa: PLC0415
    from ..core import config as C  # noqa: PLC0415
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 2:
        sys.stderr.write("usage: python -m harness branch-check <repo> <branch>\n")
        return 2
    v = verdict(current_branch(args[0]), args[1], C.load().str("HARNESS_PROTECTED_BRANCHES").split())
    (sys.stdout if v.may_push else sys.stderr).write("%s: %s\n" % (v.kind, explain(v)))
    return 0 if v.may_push else 1
