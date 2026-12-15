import json
import os
import threading
from datetime import datetime, timedelta, timezone

import pytest

from harness.core import atomicio, ratelimit, statestore
from harness.prepush import starvation
from harness.plugins.tracker.local_json import LocalJsonTracker

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


# ── atomicio ───────────────────────────────────────────────────────────────────────────────────
def test_tmp_name_is_hidden_and_unique(tmp_path):
    a = atomicio.tmp_name_for(tmp_path / "x.json", pid=1, tid=2)
    assert os.path.basename(a).startswith(".") and a.endswith(".tmp") and "1-2" in a


def test_atomic_write_keeps_mode(tmp_path):
    p = tmp_path / "secret.json"
    p.write_text("{}")
    os.chmod(p, 0o600)
    atomicio.write_json_atomic(p, {"a": 1})
    assert json.loads(p.read_text()) == {"a": 1}
    assert (os.stat(p).st_mode & 0o777) == 0o600
    assert [f for f in os.listdir(tmp_path) if f.endswith(".tmp")] == []


def test_sweep_only_old_pid_tmps(tmp_path):
    p = str(tmp_path / "state.json")
    old, young, other = p + ".123.tmp", p + ".456.tmp", p + ".abc.tmp"
    for f in (old, young, other):
        open(f, "w").close()
    os.utime(old, (0, 0))
    removed = atomicio.sweep_stale_pid_tmps(p, min_age_s=3600)
    assert removed == [old] and os.path.exists(young) and os.path.exists(other)


# ── statestore ─────────────────────────────────────────────────────────────────────────────────
def test_merge_never_drops_unrelated_keys(tmp_path):
    p = str(tmp_path / "state.json")
    statestore.merge(p, {"a": 1, "cfg": {"x": 1, "y": 2}, "merged": ["u1"]}, create_ok=True)
    st = statestore.merge(p, {"cfg": {"y": 3}, "merged": ["u1", "u2"]}, append_keys={"merged"})
    assert st == {"a": 1, "cfg": {"x": 1, "y": 3}, "merged": ["u1", "u2"]}


def test_merge_requires_existing_file_unless_create_ok(tmp_path):
    with pytest.raises(FileNotFoundError):
        statestore.merge(str(tmp_path / "nope.json"), {"a": 1})


def test_load_modes(tmp_path):
    p = tmp_path / "s.json"
    assert statestore.load_lenient(str(p)) == {}
    p.write_text("{broken")
    with pytest.raises(ValueError):
        statestore.load_lenient(str(p))  # corruption must surface, not look idle


def test_concurrent_merges_lose_nothing(tmp_path):
    p = str(tmp_path / "s.json")
    statestore.merge(p, {}, create_ok=True)

    def worker(i):
        for j in range(10):
            statestore.merge(p, {"k%d_%d" % (i, j): 1})

    ts = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(statestore.load_strict(p)) == 40


# ── ratelimit ──────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("value,expected", [
    (None, "none"), ("", "none"), (0, "none"), (False, "none"),
    ((NOW + timedelta(minutes=5)).isoformat(), "blocked"),
    ((NOW - timedelta(minutes=5)).isoformat(), "expired"),
    ("garbage", "expired"), ("2026-01-01T13:00:00", "expired"),   # naive -> unreadable -> expired
])
def test_pause_state(value, expected):
    assert ratelimit.pause_state(value, now=NOW) == expected


def test_pause_phrase_is_self_evident():
    assert "wait 0s" in ratelimit.pause_phrase(NOW.isoformat(), now=NOW)
    assert "1h5min" in ratelimit.pause_phrase((NOW + timedelta(minutes=65)).isoformat(), now=NOW)
    assert "unreadable" in ratelimit.pause_phrase("x", now=NOW)


# ── starvation ─────────────────────────────────────────────────────────────────────────────────
VITEST_TAIL = " Test Files  40 failed | 160 passed (200)\n      Tests  1900 passed (1900)\n"


def test_starvation_needs_both_signals():
    assert starvation.diagnose(VITEST_TAIL + "Error: The service is no longer running")["verdict"] \
        == "resource-starvation"
    assert starvation.diagnose(VITEST_TAIL)["verdict"] == "mass-collect-failure-ambiguous"
    assert starvation.diagnose("FATAL: JavaScript heap out of memory")["verdict"] \
        == "resource-starvation-suspected"
    assert starvation.diagnose("1 failed, 300 passed") is None


def test_truncated_log_is_not_zero_failures():
    # "Tests" line missing: unknown, not "0 failed" -> no mass fingerprint invented
    assert starvation.signals(" Test Files  40 failed | 2 passed (42)\n")["mass_collect_failure"] is False


# ── tracker ────────────────────────────────────────────────────────────────────────────────────
def test_local_tracker_roundtrip(tmp_path):
    t = LocalJsonTracker(str(tmp_path / "issues.json"))
    a = t.create("Login button overlaps", kind="bug")
    b = t.create("Export to CSV")
    assert (a.number, b.number) == ("1", "2")
    t.comment("1", "repro on narrow screens")
    assert t.set_status("1", "in_progress").status == "in_progress"
    assert t.get("1").comments == ["repro on narrow screens"]
    assert [i.number for i in t.list(status="open")] == ["2"]
    with pytest.raises(KeyError):
        t.set_status("9", "done")
    with pytest.raises(ValueError):
        t.create("x", kind="chore")


# ── pathglob ───────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("path,pattern,ok", [
    ("lib/x.py", "lib/*.py", True),
    ("lib/sub/x.py", "lib/*.py", False),          # the fnmatch trap
    ("a/b", "a/**/b", True),
    ("a/x/y/b", "a/**/b", True),
    ("a/x/y", "a/**", True),
    ("a", "a/**", False),
    ("d/e/x.md", "**/*.md", True),
    ("x.md", "**/*.md", True),
    ("ab.py", "a?.py", True),
    ("a/.py", "a?.py", False),
])
def test_pathglob_star_stays_in_its_segment(path, pattern, ok):
    from harness.core import pathglob
    assert pathglob.match(path, pattern) is ok


def test_bad_lock_timeout_does_not_leak_a_file_descriptor(tmp_path, monkeypatch):
    p = str(tmp_path / "s.json")
    statestore.merge(p, {}, create_ok=True)
    monkeypatch.setenv("HARNESS_STATE_LOCK_TIMEOUT_S", "soon")
    fd_dir = "/dev/fd" if os.path.isdir("/dev/fd") else "/proc/self/fd"
    before = len(os.listdir(fd_dir))
    for _ in range(5):
        with pytest.raises(ValueError):
            statestore.merge(p, {"a": 1})
    assert len(os.listdir(fd_dir)) == before
