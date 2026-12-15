"""Reap the throwaway test worktrees a killed pre-push left behind (verdict pure + thin IO).

The pre-push gate tests the exact pushed commit in a throwaway ``git worktree`` when ``HEAD``
differs or is dirty, and removes it in a ``finally``. ``SIGKILL`` (``kill -9``, the OOM killer, a
power cut) skips every ``finally``: the checkout stays on disk *and* stays registered in the
repository's worktree list, which ``git worktree prune`` does not clean (prune only drops entries
whose directory is already gone). On a busy machine they pile up by the dozen.

The worktree lives at ``<tmp>/prepush-<pid>-<random>/tree`` (``run.py`` puts the hook's pid in the
name). A tree is reaped only when **all** of these hold (anything not knowable -> keep):

1. its parent directory name is exactly ``prepush-<digits>-<suffix>``;
2. that pid is certainly gone (:data:`PID_DEAD`; a recycled pid only makes us keep more);
3. it is at least :data:`MIN_AGE_S` old;
4. it is registered in *this* repository's worktree list (positive evidence that it is ours —
   the temp directory is shared with everything else on the machine).

It is not a gate: reaping never blocks a push. :func:`reap` swallows its own errors and reports
them as lines.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from typing import Callable, List, Optional

PREFIX = "prepush-"
_NAME = re.compile(r"^prepush-(\d+)-[A-Za-z0-9_]+$")
PID_ALIVE, PID_DEAD, PID_UNKNOWN = "alive", "dead", "unknown"
MIN_AGE_S = 600
MAX_PER_RUN = 20
REAP, KEEP = "reap", "keep"


def tmp_prefix(pid: int) -> str:
    """The ``tempfile.mkdtemp`` prefix ``run.py`` uses for its test worktree."""
    return "%s%d-" % (PREFIX, pid)


def pid_of(dirname: str) -> Optional[int]:
    m = _NAME.match(dirname or "")
    return int(m.group(1)) if m else None


def pid_state(pid: int) -> str:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return PID_DEAD
    except PermissionError:
        return PID_ALIVE
    except OSError:
        return PID_UNKNOWN
    return PID_ALIVE


def verdict(dirname: str, *, pid_status: str, age_s: Optional[float], registered: bool,
            min_age_s: float = MIN_AGE_S) -> str:
    if pid_of(dirname) is None:
        return KEEP
    if pid_status != PID_DEAD:
        return KEEP
    if age_s is None or age_s < min_age_s:
        return KEEP
    return REAP if registered else KEEP


def registered_trees(repo: str) -> Optional[List[str]]:
    p = subprocess.run(["git", "worktree", "list", "--porcelain"], cwd=repo,
                       capture_output=True, text=True, errors="replace")
    if p.returncode != 0:
        return None
    return [os.path.realpath(line[len("worktree "):]) for line in p.stdout.splitlines() if line.startswith("worktree ")]


def reap(repo: str, *, now: Optional[float] = None, pid_status: Callable[[int], str] = pid_state,
         log: Callable[[str], None] = lambda s: None) -> List[str]:
    """Remove dead test worktrees of ``repo``. Returns the removed paths. Never raises."""
    removed: List[str] = []
    try:
        trees = registered_trees(repo)
        if trees is None:
            return removed
        now = time.time() if now is None else now
        for wt in trees:
            parent = os.path.dirname(wt)
            name = os.path.basename(parent)
            pid = pid_of(name)
            if pid is None or os.path.basename(wt) != "tree":
                continue
            try:
                age = now - os.stat(parent).st_mtime
            except OSError:
                age = None
            if verdict(name, pid_status=pid_status(pid), age_s=age, registered=True) != REAP:
                continue
            p = subprocess.run(["git", "worktree", "remove", "--force", wt], cwd=repo,
                               capture_output=True, text=True, errors="replace")
            if p.returncode != 0:
                log("pre-push: could not remove stale test worktree %s: %s" % (wt, p.stderr.strip()[:200]))
                continue
            shutil.rmtree(parent, ignore_errors=True)
            removed.append(wt)
            log("pre-push: removed stale test worktree %s (pid %d is gone)" % (wt, pid))
            if len(removed) >= MAX_PER_RUN:
                break
        if removed:
            subprocess.run(["git", "worktree", "prune"], cwd=repo,
                           capture_output=True, text=True, errors="replace")
    except Exception as e:  # noqa: BLE001 - reaping must never block a push
        log("pre-push: reaping stale test worktrees failed (%s: %s); continuing" % (type(e).__name__, e))
    return removed
