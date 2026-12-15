"""Process-tree stopping (pods/proctree)."""
import os
import signal
import subprocess
import sys
import time

import pytest

from harness.pods import proctree as T


def row(pid, ppid, pgid=None, age=100, stat="S", cmd="x"):
    return T.Row(pid, ppid, pid if pgid is None else pgid, age, stat, cmd)


def table(*rows):
    return {r.pid: r for r in rows}


# 1 init; 50 login shell; 60 = the caller (child of 50)
# 100 = a test runner (group leader), 101/102 its children, 103 a grandchild
# 104 = a worker of group 100 adopted by init (ppid chain broken)
# 200 = another agent's runner (not ours), 201 its child
BASE = table(row(1, 0, 1), row(50, 1), row(60, 50, 50), row(100, 50), row(101, 100, 100), row(102, 100, 100),
             row(103, 101, 100), row(104, 1, 100), row(200, 50), row(201, 200, 200))


def test_parse_ps_and_etime():
    t = T.parse_ps("  100  50  100   01:02 S    python -m pytest -q\n  7 1 7 1-00:00:01 Ss  init\nbad line\n")
    assert t[100] == T.Row(100, 50, 100, 62, "S", "python -m pytest -q") and t[7].age_s == 86401
    assert T.parse_etime("x") == -1 and T.parse_etime("02:03:04") == 7384


def test_plan_takes_the_tree_and_the_led_group_but_not_others():
    p = T.plan(BASE, [100], self_pid=60)
    assert p.targets == (100, 101, 102, 103, 104) and not p.refused


def test_plan_without_groups_is_the_ppid_tree_only():
    assert T.plan(BASE, [100], self_pid=60, follow_groups=False).targets == (100, 101, 102, 103)


def test_dead_leader_group_is_still_found():
    t = dict(BASE)
    del t[100], t[101], t[102]                       # leader and children gone; 103/104 adopted, same group
    t[103] = row(103, 1, 100)
    p = T.plan(t, [100], self_pid=60)
    assert p.targets == (103, 104) and p.missing == (100,)


def test_never_the_own_lineage():
    assert T.plan(BASE, [50], self_pid=60).refused == (50,)
    assert T.plan(BASE, [60, 1, 0], self_pid=60).refused == (0, 1, 60)


class World:
    """A fake process table that obeys signals (optionally: one process ignores TERM)."""

    def __init__(self, t, stubborn=()):
        self.t, self.stubborn, self.sent = dict(t), set(stubborn), []

    def snap(self):
        return dict(self.t)

    def kill(self, pid, sig):
        self.sent.append((pid, sig))
        if pid not in self.t:
            raise ProcessLookupError
        if sig == signal.SIGKILL or pid not in self.stubborn:
            del self.t[pid]


def test_kill_tree_terms_then_kills_the_stubborn():
    w = World(BASE, stubborn={103})
    res = T.kill_tree([100], grace_s=0, snap=w.snap, killer=w.kill, sleep=lambda s: None, self_pid=60)
    assert res["rc"] == T.RC_OK and res["survivors"] == []
    assert (103, signal.SIGKILL) in w.sent and 200 in w.t and 201 in w.t


def test_kill_tree_reports_an_unreadable_table_as_unknown():
    res = T.kill_tree([100], grace_s=0, snap=lambda: None, killer=lambda p, s: None, sleep=lambda s: None,
                      self_pid=60)
    assert res["rc"] == T.RC_LEFT and "cannot read" in res["note"]


def test_kill_tree_refuses_its_own_parent():
    w = World(BASE)
    res = T.kill_tree([50], grace_s=0, snap=w.snap, killer=w.kill, sleep=lambda s: None, self_pid=60)
    assert res["rc"] == T.RC_REFUSED and w.sent == []


@pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX process groups")
def test_real_tree_with_orphaned_grandchildren(tmp_path):
    # A group leader whose children fork sleepers; the leader's direct child exits early so the
    # sleeper is re-parented - only the group id still ties it to the tree.
    script = "(sleep 300 &) ; sleep 300 & wait"
    p = subprocess.Popen(["sh", "-c", script], start_new_session=True)
    try:
        deadline = time.time() + 10
        while time.time() < deadline:
            t = T.snapshot()
            members = [r for r in (t or {}).values() if r.pgid == p.pid and "sleep" in r.command]
            if len(members) >= 2:
                break
            time.sleep(0.1)
        assert len(members) >= 2, "test setup: sleepers did not start"
        res = T.kill_tree([p.pid], grace_s=2)
        assert res["rc"] == T.RC_OK, res
        p.wait(timeout=10)
        t = T.snapshot() or {}
        assert not [r for r in t.values() if r.pgid == p.pid and not r.stat.startswith("Z")]
    finally:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except OSError:
            pass


def test_cli_usage_and_dry_run(capsys):
    assert T.main([]) == T.RC_USAGE
    assert T.main(["--dry-run", str(2 ** 22 + 12345)]) == T.RC_OK
    assert "would stop: -" in capsys.readouterr().out
