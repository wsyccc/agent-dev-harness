"""Stopping a process means stopping its whole tree — and the process groups it leads.

The incident: an agent in a pod wanted to stop a test run and killed by parent pid
(``pkill -P <pid>``). That reached only the *direct* children, the test runner's main processes;
their forked workers (grandchildren) got no signal, were adopted by init and kept running — over a
dozen orphans of more than a gigabyte each on a 16 GB machine. One of the two parent pids belonged
to another agent's test run in the same pod, so that was killed too. Choosing by pid picked the
right *identity*, but only one *node*; what has to stop is a tree.

:func:`plan` computes, from one process-table snapshot, the set to stop:

* the roots that are still alive, plus all their descendants (by ppid);
* every member of a process group led by one of those processes, or whose group id is a root's pid
  (Claude Code runs each Bash command in its own group; when the main process is gone and its
  workers were adopted, the ppid chain is broken but the group id is still there — POSIX never
  hands out a group leader's pid while the group has members), plus *their* descendants;
* **never** the caller's own lineage (itself and its ancestors): a root in that lineage, or a pid
  <= 1, is refused.

:func:`kill_tree` sends TERM to all, waits ``grace_s``, re-snapshots and also signals members that
appeared meanwhile (new forks in the same groups), then KILLs what is still the same process
(same group id, not younger than when first seen — a recycled pid is not ours), and checks again.

It does not judge *ownership* ("did this agent start that process?"); a gate that has the session
transcript decides that. ``follow_groups=False`` stops only the ppid tree — for supervisors that
deliberately keep detached helpers in the group of something that is being restarted.

Exit codes of the CLI (``python -m harness killtree``): 0 = nothing left (including "nothing to
stop"), 1 = usage, 2 = refused (own lineage / pid <= 1), 3 = survivors or the process table could
not be read (a table that cannot be read is "cannot tell", never "all gone").
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import time
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Set

PS_COLUMNS = "pid=,ppid=,pgid=,etime=,stat=,command="
PS_TIMEOUT_S = 10.0
MAX_PASSES = 3
RC_OK, RC_USAGE, RC_REFUSED, RC_LEFT = 0, 1, 2, 3


class Row(NamedTuple):
    pid: int
    ppid: int
    pgid: int
    age_s: int      # -1 = unknown
    stat: str       # ``Z…`` = zombie (already dead)
    command: str


class Plan(NamedTuple):
    targets: tuple
    refused: tuple
    missing: tuple


def parse_etime(value: str) -> int:
    """``[[DD-]HH:]MM:SS`` -> seconds; -1 when unparsable (never 0: that reads as "just started")."""
    try:
        days, _, rest = value.strip().rpartition("-")
        parts = [int(x) for x in rest.split(":")]
        if not 1 <= len(parts) <= 3:
            return -1
        while len(parts) < 3:
            parts.insert(0, 0)
        h, m, s = parts
        return (int(days) if days else 0) * 86400 + h * 3600 + m * 60 + s
    except ValueError:
        return -1


def parse_ps(stdout: str) -> Dict[int, Row]:
    table: Dict[int, Row] = {}
    for line in (stdout or "").splitlines():
        parts = line.strip().split(None, 5)
        if len(parts) < 5:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        table[pid] = Row(pid, ppid, pgid, parse_etime(parts[3]), parts[4], parts[5] if len(parts) > 5 else "")
    return table


def snapshot(timeout_s: float = PS_TIMEOUT_S) -> Optional[Dict[int, Row]]:
    """The whole process table, or None when it cannot be read (no ps, timeout, error, empty)."""
    ps = shutil.which("ps")
    if not ps:
        return None
    try:
        p = subprocess.run([ps, "-ww", "-Ao", PS_COLUMNS], capture_output=True, text=True, errors="replace",
                           timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        return None
    return (parse_ps(p.stdout) or None) if p.returncode == 0 else None


def alive(table: Dict[int, Row], pid: int) -> bool:
    row = table.get(pid)
    return row is not None and not row.stat.startswith("Z")


def descendants(table: Dict[int, Row], roots: Iterable[int]) -> Set[int]:
    kids: Dict[int, List[int]] = {}
    for row in table.values():
        kids.setdefault(row.ppid, []).append(row.pid)
    out: Set[int] = set()
    todo = [r for r in roots]
    while todo and len(out) < 100_000:
        for c in kids.get(todo.pop(), ()):
            if c not in out:
                out.add(c)
                todo.append(c)
    return out


def lineage(table: Dict[int, Row], pid: int) -> Set[int]:
    """``pid`` and its ancestors (bounded)."""
    out, cur = {int(pid)}, int(pid)
    for _ in range(256):
        row = table.get(cur)
        if row is None or row.ppid <= 0 or row.ppid in out:
            break
        out.add(row.ppid)
        cur = row.ppid
    return out


def tree_members(table: Dict[int, Row], roots: Iterable[int], *, follow_groups: bool = True) -> Set[int]:
    roots = {int(r) for r in roots if int(r) > 1}
    members = {r for r in roots if r in table}
    members |= descendants(table, members)
    if follow_groups:
        groups = {p for p in members if table[p].pgid == p} | roots
        members |= {p for p, row in table.items() if row.pgid in groups}
        members |= descendants(table, members)
    return members - {0, 1}


def plan(table: Dict[int, Row], roots: Iterable[int], *, self_pid: int, follow_groups: bool = True) -> Plan:
    roots = [int(r) for r in roots]
    mine = lineage(table, self_pid)
    refused = tuple(sorted({r for r in roots if r <= 1 or r in mine}))
    usable = [r for r in roots if r not in refused]
    missing = tuple(sorted({r for r in usable if r not in table}))
    return Plan(tuple(sorted(tree_members(table, usable, follow_groups=follow_groups) - mine)), refused, missing)


def _signal(pid: int, sig: int, killer: Callable[[int, int], None]) -> None:
    try:
        killer(pid, sig)
    except OSError:      # gone, not ours (EPERM): the final check reports what is left
        pass


def kill_tree(roots: Iterable[int], *, grace_s: float, dry_run: bool = False,
              snap: Callable[[], Optional[Dict[int, Row]]] = snapshot,
              killer: Callable[[int, int], None] = os.kill, sleep: Callable[[float], None] = time.sleep,
              clock: Callable[[], float] = time.monotonic, self_pid: Optional[int] = None,
              follow_groups: bool = True) -> dict:
    """Stop the trees of ``roots``. -> ``{rc, targets, refused, missing, survivors, note}``.
    All IO is injectable; the set is :func:`plan`'s."""
    roots = [int(r) for r in roots]
    self_pid = os.getpid() if self_pid is None else int(self_pid)
    table = snap()
    out = {"rc": RC_OK, "targets": [], "refused": [], "missing": [], "survivors": [], "note": ""}
    if table is None:
        out.update(rc=RC_LEFT, note="cannot read the process table; no signal was sent")
        return out
    p = plan(table, roots, self_pid=self_pid, follow_groups=follow_groups)
    out.update(targets=list(p.targets), refused=list(p.refused), missing=list(p.missing))
    if p.refused:
        out.update(rc=RC_REFUSED, note="refused: %s is this process, one of its ancestors, or pid <= 1"
                   % ", ".join(map(str, p.refused)))
        return out
    if dry_run or not p.targets:
        if not p.targets:
            out["note"] = "nothing to stop (%s already gone)" % ", ".join(map(str, roots))
        return out
    known = {t: table[t] for t in p.targets}
    groups = ({r for r in roots} | {t for t in p.targets if table[t].pgid == t}) if follow_groups else set()

    def ours(tbl: Dict[int, Row], pid: int) -> bool:
        row, was = tbl.get(pid), known.get(pid)
        if row is None or was is None or row.stat.startswith("Z") or row.pgid != was.pgid:
            return False
        return was.age_s < 0 or row.age_s < 0 or row.age_s >= was.age_s

    def wait_gone(pids: Set[int], budget: float):
        deadline, last = clock() + max(0.0, budget), None
        while True:
            got = snap()
            if got is not None:
                last = got
                if not any(ours(got, q) for q in pids):
                    return last
            if clock() >= deadline:
                return last
            sleep(0.1)

    signalled: Set[int] = set()
    for pid in sorted(known):
        _signal(pid, signal.SIGTERM, killer)
        signalled.add(pid)
    for _ in range(MAX_PASSES):
        tbl = wait_gone(signalled, grace_s)
        if tbl is None:
            break
        mine = lineage(tbl, self_pid)
        live = {q for q in signalled if ours(tbl, q)}
        live_groups = groups & {known[q].pgid for q in live}
        fresh = (descendants(tbl, live) | {q for q, row in tbl.items() if row.pgid in live_groups}) - mine
        fresh = {q for q in fresh if alive(tbl, q) and q > 1} - signalled
        if not fresh:
            break
        known.update({q: tbl[q] for q in fresh})
        for q in sorted(fresh):                 # signal what was found at once, not next pass
            _signal(q, signal.SIGTERM, killer)
            signalled.add(q)
    out["targets"] = sorted(signalled)
    tbl = wait_gone(signalled, 0.0)
    if tbl is None:
        out.update(rc=RC_LEFT, survivors=sorted(signalled),
                   note="TERM sent, then the process table could not be read: cannot tell what is left; "
                        "no KILL sent (identity cannot be checked). Run again.")
        return out
    left = sorted(q for q in signalled if ours(tbl, q))
    for q in left:
        _signal(q, signal.SIGKILL, killer)
    if left:
        tbl = wait_gone(set(left), max(1.0, grace_s))
        left = sorted(left) if tbl is None else sorted(q for q in left if ours(tbl, q))
    out["survivors"] = left
    if left:
        out.update(rc=RC_LEFT, note="still running after TERM and KILL: %s" % ", ".join(map(str, left)))
    return out


def main(argv=None) -> int:
    """``python -m harness killtree [--dry-run] [--no-groups] [--grace S] <pid>…``"""
    import argparse  # noqa: PLC0415
    from ..core import config as C  # noqa: PLC0415
    ap = argparse.ArgumentParser(prog="harness killtree", description="stop process trees (see harness/pods/proctree.py)")
    ap.add_argument("pids", nargs="+", type=int)
    ap.add_argument("--dry-run", action="store_true", help="print what would be stopped")
    ap.add_argument("--no-groups", action="store_true", help="only the ppid tree, not led process groups")
    ap.add_argument("--grace", type=float, default=None, help="seconds between TERM and KILL")
    try:
        a = ap.parse_args(argv)
    except SystemExit:
        return RC_USAGE
    grace = a.grace if a.grace is not None else C.load().float("HARNESS_KILL_GRACE_S")
    res = kill_tree(a.pids, grace_s=grace, dry_run=a.dry_run, follow_groups=not a.no_groups)
    print(("would stop" if a.dry_run else "stopped") + ": " + (" ".join(map(str, res["targets"])) or "-"))
    if res["note"]:
        sys.stderr.write(res["note"] + "\n")
    return int(res["rc"])
