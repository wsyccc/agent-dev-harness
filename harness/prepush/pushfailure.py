"""Why did this ``git push`` fail, and what is the next step? (pure functions)

``git push`` opens the connection to the remote **before** it runs the ``pre-push`` hook. When the
hook runs the full test suite for longer than the remote's idle timeout, the remote closes the
idle connection; the hook then finishes green and git writes into a dead socket: SIGPIPE, rc 141,
``Connection … closed by remote host``. Tests green, nothing pushed, minutes of CPU spent. On any
machine whose full suite outlasts the remote's idle timeout, the first plain push of a new commit
fails this way — every time.

So a failed push needs an honest diagnosis, because the three common failures want three
different next steps:

========================== =================================== ===================================
kind                        fingerprint                         next step
========================== =================================== ===================================
``remote-closed``           rc 141 / -13, "closed by remote",   push again: the green run left a
                            "connection reset", "broken pipe"   receipt, so the hook is quick now
``ref-race``                "non-fast-forward", "fetch first",  merge the remote branch (not
                            "cannot lock ref"                   rebase: a new sha voids the receipt)
``other``                   anything else (red tests, auth …)   read the hook's / git's own output
========================== =================================== ===================================

``ref-race`` is checked first: that rejection comes *from* the remote over a live connection, and
re-pushing as-is cannot fix it.

:func:`remote_verdict` answers the question worth asking *before* a long test run: has the remote
branch moved past what we are about to push? If so the push is doomed whatever the tests say.

Nothing here decides *whether* tests run — that is the pre-push hook's job alone; this module only
explains outcomes and picks the next step (see ``prepush/testfirst.py``).
"""
from __future__ import annotations

from typing import Callable, List, Optional, Sequence

KIND_OK, KIND_REMOTE_CLOSED, KIND_REF_RACE, KIND_OTHER = "ok", "remote-closed", "ref-race", "other"
SIGPIPE_RCS = frozenset({141, -13})
REMOTE_CLOSED_MARKERS = ("closed by remote host", "connection reset by peer", "broken pipe",
                         "the remote end hung up unexpectedly")
REF_RACE_MARKERS = ("cannot lock ref", "fetch first", "non-fast-forward")
REJECT_LINE_MARKERS = ("! [", "error:", "fatal:", "remote:", "rejected", "hint: updates were rejected")
HELP_FLAGS = frozenset({"-h", "--help"})

REMOTE_OK, REMOTE_AHEAD, REMOTE_UNKNOWN = "ok", "ahead", "unknown"


def normalize_rc(rc) -> Optional[int]:
    """Signal deaths in shell form (-13 -> 141); unreadable -> None."""
    try:
        r = int(rc)
    except (TypeError, ValueError):
        return None
    return 128 - r if r < 0 else r


def classify(rc, stderr_text: str) -> str:
    r = normalize_rc(rc)
    if r == 0:
        return KIND_OK
    low = (stderr_text or "").lower()
    if any(m in low for m in REF_RACE_MARKERS):
        return KIND_REF_RACE
    if r in SIGPIPE_RCS or any(m in low for m in REMOTE_CLOSED_MARKERS):
        return KIND_REMOTE_CLOSED
    return KIND_OTHER


def wants_help(argv: Sequence[str]) -> bool:
    """Asking for usage never opens a connection or runs tests."""
    return any(str(a) in HELP_FLAGS for a in (argv or ()))


def split_push_args(argv: Sequence[str]):
    """``[remote, refspec…]`` positional arguments of a ``git push`` command line -> (remote, refspecs).
    Only words not starting with ``-`` count (an option with a separate value is misread; the
    estimate then falls back to defaults, which is harmless — the hook judges the real push)."""
    pos = [str(a) for a in (argv or ()) if not str(a).startswith("-")]
    return (pos[0] if pos else ""), pos[1:]


def is_forced(argv: Sequence[str]) -> bool:
    """A forced push (``-f`` alone or bundled, ``--force``, ``--force-with-lease…``,
    ``--force-if-includes``, a ``+refspec``): the remote being ahead is then intended."""
    for a in (str(x) for x in (argv or ())):
        if a == "--force" or a.startswith("--force-with-lease") or a == "--force-if-includes":
            return True
        if len(a) > 1 and a[0] == "-" and a[1] != "-" and "f" in a[1:]:
            return True
    _remote, specs = split_push_args(argv)
    return any(sp.startswith("+") for sp in specs)


def source_rev(argv: Sequence[str]) -> str:
    """The local revision a push sends: the source side of a single refspec, else ``HEAD``.
    ``""`` = a pure deletion (``:branch``), nothing to test."""
    _remote, specs = split_push_args(argv)
    if len(specs) == 1:
        return specs[0].lstrip("+").split(":", 1)[0]
    return "HEAD"


def dest_branch(argv: Sequence[str], current_branch: str) -> str:
    """The remote branch name a push updates (``a:b`` -> ``b``; ``a`` -> ``a``; none -> current)."""
    _remote, specs = split_push_args(argv)
    if len(specs) == 1:
        spec = specs[0].lstrip("+")
        dst = spec.split(":", 1)[1] if ":" in spec else spec
        if dst in ("HEAD", ""):
            dst = current_branch
        return dst[len("refs/heads/"):] if dst.startswith("refs/heads/") else dst
    return current_branch if not specs else ""


def remote_verdict(remote_tip: Optional[str], pushed_sha: str, *, have_object: Callable[[str], bool],
                   is_ancestor: Callable[[str, str], Optional[bool]]) -> str:
    """Has the remote branch moved past us? ``remote_tip``: ``""`` = no such branch, ``None`` = not
    read. A tip we do not have locally cannot be our ancestor (ancestors are all local) -> ahead.
    Anything not decidable -> unknown (push anyway; git refuses if it must). Not a gate: it only
    saves a doomed full test run."""
    if remote_tip is None or not (pushed_sha or "").strip():
        return REMOTE_UNKNOWN
    tip = remote_tip.strip()
    if not tip or tip == pushed_sha.strip():
        return REMOTE_OK
    try:
        if not have_object(tip):
            return REMOTE_AHEAD
        anc = is_ancestor(tip, pushed_sha)
    except Exception:  # noqa: BLE001
        return REMOTE_UNKNOWN
    if anc is None:
        return REMOTE_UNKNOWN
    return REMOTE_OK if anc else REMOTE_AHEAD


def rejection_lines(stderr_text: str, limit: int = 20) -> List[str]:
    """git's own rejection lines from the tail of a push log (they scroll away behind test output)."""
    out = [ln.rstrip() for ln in (stderr_text or "").splitlines()
           if any(m in ln.lower() for m in REJECT_LINE_MARKERS)]
    return out[-limit:]


def advice(kind: str, *, remote: str, branch: str, receipt_ready: bool) -> str:
    """The next step for a failed push. Every branch names a way that works; none skips a hook."""
    if kind == KIND_REMOTE_CLOSED:
        if receipt_ready:
            return ("the remote closed the idle connection while the hook ran, and the automatic "
                    "retry failed too. The green receipt is recorded, so the hook is quick now: push "
                    "again in a moment; if it keeps failing, check the network / the remote.")
        return ("the remote closed the idle connection while the hook ran, and there is no green "
                "receipt for this commit, so a plain re-push would run the full suite again and be "
                "cut off the same way. Fix what kept the receipt from being recorded (see above), "
                "then run `python -m harness push` again.")
    if kind == KIND_REF_RACE:
        return ("the remote branch moved while the tests ran (not a test failure). Merge it - "
                "`git fetch %s && git merge --no-edit %s/%s` - and push again; a merge keeps the "
                "tested commit as an ancestor, so the hook only runs the guard suite. Do not rebase: "
                "a new sha voids the receipt." % (remote or "origin", remote or "origin", branch or "<branch>"))
    if kind == KIND_OTHER:
        return "read the hook's / git's output above; fix what it reports. Never skip the hook."
    return ""
