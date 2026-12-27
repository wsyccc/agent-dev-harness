"""Processes nobody waits for any more: what may be stopped, what a person should look at.

    python -m harness orphans            # report; exit 1 when there is something
    python -m harness orphans --stop     # also stop the leftovers of dead test runs

A killed pre-push leaves two things behind: its throwaway work tree (``prepush/probetree`` removes it)
and the test processes in it, adopted by init and still holding memory and ports. Agent sessions get
orphaned the same way when the terminal or driver that started them dies.

Age proves nothing (a five-day-old process may belong to a five-day-old session) and neither does a
name. What counts is evidence of ownership plus a dead owner:

=========== ==================================================================== ==============
kind         evidence                                                             verdict
=========== ==================================================================== ==============
test-run     its working directory is a pre-push test tree                        ``stop``
             (``…/prepush-<pid>-<random>/tree``), pid ``<pid>`` is certainly
             gone, it is an orphan without a terminal, older than
             :data:`TEST_MIN_AGE_S`
agent        an agent CLI, orphaned, without a terminal, older than               ``look``
             :data:`AGENT_MIN_AGE_S` — it may still be working, or be run by a
             service manager, so it is only ever reported
=========== ==================================================================== ==============

Everything else is not mentioned. Failure direction: anything that cannot be read (the process table,
a working directory, an age, the owner's state) leaves the process alone — a missed leftover is still
there next time, a wrongly stopped process is lost work. A recycled owner pid also only keeps more.
Each target is judged again on a fresh process table right before it is stopped.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from typing import Callable, Dict, List, Mapping, NamedTuple, Optional

from ..core import config as C
from ..dispatch import busy
from ..prepush import probetree
from . import proctree

STOP, LOOK, KEEP = "stop", "look", "keep"
TEST_RUN, AGENT = "test-run", "agent"
TEST_MIN_AGE_S = 600
AGENT_MIN_AGE_S = 3 * 3600
ADOPTERS = frozenset({"launchd", "systemd", "init"})
NO_TTY = frozenset({"", "?", "??", "-"})
PS_COLUMNS = "pid=,ppid=,uid=,tty=,etime=,command="
RC_CLEAN, RC_FOUND, RC_CANNOT = 0, 1, 3


class Proc(NamedTuple):
    pid: int
    ppid: int
    uid: int
    tty: str
    age_s: int                  # -1 = unknown
    command: str


class Verdict(NamedTuple):
    action: str
    kind: str = ""
    why: str = ""


def parse_ps(text: str) -> Dict[int, Proc]:
    table = {}
    for line in (text or "").split("\n"):
        f = line.split(None, 5)
        if len(f) == 6 and f[0].isdigit() and f[1].isdigit() and f[2].isdigit():
            table[int(f[0])] = Proc(int(f[0]), int(f[1]), int(f[2]), f[3], proctree.parse_etime(f[4]), f[5])
    return table


def snapshot(timeout_s: float = proctree.PS_TIMEOUT_S) -> Optional[Dict[int, Proc]]:
    """The process table, or None when it cannot be read."""
    try:
        p = subprocess.run(["ps", "-ww", "-Ao", PS_COLUMNS], capture_output=True, text=True, errors="replace",
                           timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        return None
    return (parse_ps(p.stdout) or None) if p.returncode == 0 else None


def is_orphan(p: Proc, table: Mapping[int, Proc]) -> bool:
    """Adopted by init or a user-level service manager. A parent missing from the table is not proof."""
    if p.ppid == 1:
        return True
    parent = table.get(p.ppid)
    words = parent.command.split() if parent else []
    return bool(words) and os.path.basename(words[0]) in ADOPTERS


def owner_pid(cwd: Optional[str]) -> Optional[int]:
    """The pre-push process whose test tree ``cwd`` is in."""
    parts = (cwd or "").split("/")
    for name, sub in zip(parts, parts[1:]):
        if re.match(r"tree(?: \(deleted\))?$", sub) and probetree.pid_of(name) is not None:
            return probetree.pid_of(name)
    return None


def candidate(p: Proc, table: Mapping[int, Proc], uid: int) -> bool:
    """Worth reading the working directory of: mine, orphaned, no terminal."""
    return p.uid == uid and p.pid > 1 and p.tty in NO_TTY and is_orphan(p, table)


def judge(p: Proc, table: Mapping[int, Proc], *, uid: int, cwd: Optional[str],
          pid_state: Callable[[int], str]) -> Verdict:
    """Pure, given ``pid_state`` (``probetree.PID_*``)."""
    if not candidate(p, table, uid) or p.age_s < 0:
        return Verdict(KEEP)
    if busy.is_agent(p.command):            # first: an agent in a test tree is still an agent
        if p.age_s < AGENT_MIN_AGE_S:
            return Verdict(KEEP)
        return Verdict(LOOK, AGENT, "orphaned agent session, running for %dh in %s"
                       % (p.age_s // 3600, cwd or "an unreadable directory"))
    owner = owner_pid(cwd)
    if owner is None or p.age_s < TEST_MIN_AGE_S or pid_state(owner) != probetree.PID_DEAD:
        return Verdict(KEEP)
    return Verdict(STOP, TEST_RUN, "left over from the test run of pid %d, which is gone" % owner)


def find(table: Mapping[int, Proc], *, uid: int, cwds: Callable[[List[int]], Mapping[int, str]] = busy.cwds_of,
         pid_state: Callable[[int], str] = probetree.pid_state) -> Dict[int, Verdict]:
    """``{pid: verdict}`` of everything that is not KEEP."""
    pids = [p.pid for p in table.values() if candidate(p, table, uid)]
    where = cwds(pids)
    found = {q: judge(table[q], table, uid=uid, cwd=where.get(q), pid_state=pid_state) for q in sorted(pids)}
    return {q: v for q, v in found.items() if v.action != KEEP}


def still_same(before: Proc, table: Optional[Mapping[int, Proc]]) -> bool:
    now = (table or {}).get(before.pid)
    return now is not None and now.command == before.command and now.age_s >= before.age_s


def stop(before: Proc, *, uid: int, grace_s: float, snap: Callable[[], Optional[Dict[int, Proc]]] = snapshot,
         find_: Callable[..., Dict[int, Verdict]] = find, kill: Callable[..., dict] = proctree.kill_tree) -> str:
    """Judge ``before`` again and stop its tree. -> what happened; ``""`` = stopped."""
    table = snap()
    if table is None:
        return "cannot read the process table; left alone"
    if not still_same(before, table):
        return "already gone" if before.pid not in table else "the pid belongs to another process now; left alone"
    if find_(table, uid=uid).get(before.pid, Verdict(KEEP)).action != STOP:
        return "no longer looks left over; left alone"
    res = kill([before.pid], grace_s=grace_s)
    return "" if res["rc"] == proctree.RC_OK else res["note"] or "could not be stopped"


def main(argv=None) -> int:
    """Exit 0 = nothing (left), 1 = something was found and is still there, 3 = cannot judge."""
    ap = argparse.ArgumentParser(prog="harness orphans", description="processes left behind by dead test runs "
                                 "and orphaned agent sessions (see harness/pods/orphans.py)")
    ap.add_argument("--stop", action="store_true", help="stop leftovers of dead test runs (never agent sessions)")
    a = ap.parse_args(argv)
    uid, table = os.getuid(), snapshot()
    if table is None:
        sys.stderr.write("cannot read the process table\n")
        return RC_CANNOT
    left = 0
    for pid, v in find(table, uid=uid).items():
        line = "%d %s: %s (`%s`)" % (pid, v.kind, v.why, table[pid].command[:100])
        if a.stop and v.action == STOP:
            why = stop(table[pid], uid=uid, grace_s=C.load().float("HARNESS_KILL_GRACE_S"))
            line += " -> " + (why or "stopped")
            left += why not in ("", "already gone")
        else:
            left += 1
            if v.action == LOOK:
                line += " -> check it; to stop it: python -m harness killtree %d" % pid
        print(line)
    return RC_FOUND if left else RC_CLEAN
