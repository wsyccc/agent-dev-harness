"""pods.orphans: which processes may be stopped, which are only reported; one real leftover."""
import os
import subprocess
import sys
import time

import pytest

from harness.pods import orphans as O
from harness.prepush import probetree as PT

ME = 501
TREE = "/tmp/prepush-4242-ab12_x/tree"
DEAD = {4242: PT.PID_DEAD}


def proc(pid=10, ppid=1, uid=ME, tty="??", age=7200, command="python -m pytest -q"):
    return O.Proc(pid, ppid, uid, tty, age, command)


def judge(p, cwd=TREE, state=PT.PID_DEAD, parents=()):
    return O.judge(p, {q.pid: q for q in (p, *parents)}, uid=ME, cwd=cwd, pid_state=lambda pid: state)


@pytest.mark.guard
def test_leftover_of_a_dead_test_run():
    v = judge(proc())
    assert (v.action, v.kind) == (O.STOP, O.TEST_RUN) and "4242" in v.why
    assert judge(proc(), cwd=TREE + "/sub/dir").action == O.STOP
    assert judge(proc(), cwd=TREE + " (deleted)").action == O.STOP
    assert judge(proc(ppid=77), parents=[proc(77, command="/usr/lib/systemd/systemd --user")]).action == O.STOP


@pytest.mark.guard
@pytest.mark.parametrize("p,kw", [
    (proc(uid=0), {}),
    (proc(tty="ttys001"), {}),
    (proc(ppid=77), {"parents": [proc(77, command="bash")]}),
    (proc(ppid=77), {}),                                          # parent not in the table: no proof
    (proc(age=30), {}),
    (proc(age=-1), {}),
    (proc(), {"state": PT.PID_ALIVE}),
    (proc(), {"state": PT.PID_UNKNOWN}),
    (proc(), {"cwd": None}),
    (proc(), {"cwd": "/srv/project"}),
    (proc(), {"cwd": "/tmp/backup-prepush-4242-ab/tree"}),
    (proc(), {"cwd": "/tmp/prepush-4242-ab/other"}),
    (proc(command="vim " + TREE + "/x.py"), {"cwd": "/srv"}),   # a mention is not ownership
])
def test_everything_uncertain_is_left_alone(p, kw):
    assert judge(p, **kw).action == O.KEEP


@pytest.mark.guard
def test_agents_are_only_ever_reported():
    old = proc(command="claude -p task", age=O.AGENT_MIN_AGE_S)
    assert judge(old, cwd="/srv/x").action == O.LOOK
    assert judge(old, cwd=TREE).action == O.LOOK                   # even in a dead test tree
    assert judge(old._replace(age_s=60)).action == O.KEEP


def test_parse_ps():
    t = O.parse_ps("  10     1   501 ??       02:00:00 python -m x  y\njunk\n 11 10 501 ttys001 bad sh\n")
    assert t[10] == O.Proc(10, 1, 501, "??", 7200, "python -m x  y") and t[11].age_s == -1 and len(t) == 2


def test_stop_judges_again():
    before = proc()
    kills = []

    def kill(pids, **kw):
        kills.append(pids)
        return {"rc": 0, "note": ""}

    def run(table, action=O.STOP):
        return O.stop(before, uid=ME, grace_s=0, snap=lambda: table, kill=kill,
                      find_=lambda t, uid: {10: O.Verdict(action)})
    assert "cannot read" in run(None)
    assert run({11: proc(11)}) == "already gone"
    assert "another process" in run({10: proc(age=5)}) and "another process" in run({10: proc(command="sshd")})
    assert "no longer" in run({10: proc()}, O.KEEP)
    assert kills == []
    assert run({10: proc(age=7300)}) == "" and kills == [[10]]


def test_cli_reports_and_stops_a_real_leftover(tmp_path, monkeypatch, capsys):
    gone = subprocess.Popen([sys.executable, "-c", ""])
    gone.wait()
    tree = tmp_path / ("prepush-%d-abc" % gone.pid) / "tree"
    tree.mkdir(parents=True)
    out = subprocess.run(["sh", "-c", "sleep 60 >/dev/null 2>&1 & echo $!"], cwd=str(tree), capture_output=True,
                         text=True, stdin=subprocess.DEVNULL, start_new_session=True)
    pid = int(out.stdout)
    try:
        table = O.snapshot()
        if table is None or pid not in table or not O.is_orphan(table[pid], table):
            pytest.skip("this machine hands orphans to a process that is not init")
        monkeypatch.setattr(O, "TEST_MIN_AGE_S", 0)
        # only this process: the machine may have real leftovers, which a test must not touch
        monkeypatch.setattr(O, "candidate", lambda p, t, uid: p.pid == pid)
        assert O.main([]) == O.RC_FOUND
        assert "%d test-run" % pid in capsys.readouterr().out
        assert O.main(["--stop"]) == O.RC_CLEAN
        assert "-> stopped" in capsys.readouterr().out
        for _ in range(50):
            if pid not in (O.snapshot() or {pid: 0}):
                break
            time.sleep(0.1)
        assert O.main([]) == O.RC_CLEAN
    finally:
        try:
            os.kill(pid, 9)
        except OSError:
            pass


def test_unreadable_table_is_not_clean(monkeypatch):
    monkeypatch.setattr(O, "snapshot", lambda: None)
    assert O.main([]) == O.RC_CANNOT
