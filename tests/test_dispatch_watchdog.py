"""Unattended dispatch: transcript states, session occupancy, the watchdog, and jobs end to end
(with a fake ``claude`` that writes a transcript and commits)."""
import json
import os
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone

import pytest

from harness.core import config as C
from harness.core import ratelimit as RL
from harness.dispatch import busy as B
from harness.dispatch import jobs as J
from harness.dispatch import session as S
from harness.dispatch import watchdog as W

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)


def asst(uuid, stop="end_turn", text="ok", **kw):
    return dict({"type": "assistant", "uuid": uuid, "timestamp": "2026-01-01T12:00:00Z",
                 "message": {"stop_reason": stop, "content": [{"type": "text", "text": text}]}}, **kw)


def api_error(uuid, text, **kw):
    return dict({"type": "assistant", "uuid": uuid, "isApiErrorMessage": True,
                 "message": {"content": [{"type": "text", "text": text}]}}, **kw)


# ── session states ───────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("rec,state", [
    ({"type": "user", "uuid": "u", "message": {"content": "hi"}}, S.ACTIVE),
    (asst("a"), S.ENDED),
    (asst("a", stop=None), S.ACTIVE),
    (api_error("e", "x", quotaLimits={"status": "rejected", "resetsAt": 1767272400}), S.LIMITED),
    (api_error("e", "You've hit your session limit - resets 5pm"), S.LIMITED),
    (api_error("e", "Invalid API key", apiErrorStatus=401), S.AUTH),
    (api_error("e", "Prompt is too long"), S.FATAL),
    (api_error("e", "Overloaded", apiErrorStatus=529), S.TRANSIENT),
    (api_error("e", "429 Too Many Requests"), S.TRANSIENT),        # no quota data: short backoff
])
def test_classify_record(rec, state):
    assert S.state_of_lines([rec]).state == state


def test_reset_time_only_from_structured_data():
    st = S.state_of_lines([api_error("e", "x", quotaLimits={"status": "rejected", "resetsAt": 1767272400})])
    assert st.resets_at == datetime.fromtimestamp(1767272400, timezone.utc)
    assert S.state_of_lines([api_error("e", "You've hit your usage limit - resets 5pm")]).resets_at is None


def test_only_the_last_main_line_dialog_record_counts():
    lines = [asst("a"), {"type": "user", "uuid": "s", "isSidechain": True, "message": {}},
             {"type": "system", "uuid": "x"}, {"type": "user", "uuid": "m", "isMeta": True, "message": {}}]
    st = S.state_of_lines(lines)
    assert st.state == S.ENDED and st.uuid == "a"
    assert S.state_of_lines([]).state == S.EMPTY and S.session_state(None).state == S.EMPTY


def test_tail_reader_and_finder(tmp_path):
    proj = tmp_path / "projects" / "k"
    proj.mkdir(parents=True)
    f = proj / "sid-1.jsonl"
    f.write_text("\n".join(json.dumps(asst("a%d" % i, text="x" * 50)) for i in range(400)) + "\n")
    recs = S.read_tail(str(f), max_bytes=2000)
    assert recs and recs[-1]["uuid"] == "a399" and all(isinstance(r, dict) for r in recs)
    assert S.find_session_file("sid-1", str(tmp_path)) == str(f)
    assert S.find_session_file("nope", str(tmp_path)) is None
    assert S.last_activity(str(f)) > 0 and S.read_tail(str(tmp_path / "missing")) == []


def test_a_last_record_bigger_than_the_tail_is_still_read(tmp_path):
    """One huge tool result must not turn a live session into "no transcript" (which ends in blocked)."""
    f = tmp_path / "s.jsonl"
    big = {"type": "user", "uuid": "big", "message": {"content": "x" * (S.TAIL_BYTES + 1000)}}
    f.write_text(json.dumps(asst("a")) + "\n" + json.dumps(big) + "\n")
    st = S.session_state(str(f))
    assert (st.state, st.uuid) == (S.ACTIVE, "big")
    # the same when only non-dialog records fit into the tail
    noise = json.dumps({"type": "system", "uuid": "n", "text": "y" * 1000}) + "\n"
    f.write_text(json.dumps(asst("a")) + "\n" + noise * (S.TAIL_BYTES // 1000 + 5))
    st = S.session_state(str(f))
    assert (st.state, st.uuid) == (S.ENDED, "a")


def test_a_transcript_without_dialog_is_empty_and_ends(tmp_path):
    f = tmp_path / "s.jsonl"
    f.write_text((json.dumps({"type": "system", "text": "y" * 1000}) + "\n") * (S.TAIL_BYTES // 1000 + 5))
    assert S.session_state(str(f)).state == S.EMPTY
    assert S.session_state(str(tmp_path / "missing")).state == S.EMPTY


@pytest.mark.parametrize("sep", ["\u2028", "\u2029", "\x85"])
def test_records_are_split_on_newlines_only(tmp_path, sep):
    """JSON strings may hold U+2028 & co. unescaped; ``str.splitlines`` would cut the record in two."""
    f = tmp_path / "s.jsonl"
    recs = [{"type": "user", "uuid": "u", "message": {"content": "hi"}}, asst("a", text="one%stwo" % sep)]
    f.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs), encoding="utf-8")
    st = S.session_state(str(f))
    assert (st.state, st.uuid) == (S.ENDED, "a")


def test_last_report_finds_text_beyond_the_tail(tmp_path):
    f = tmp_path / "s.jsonl"
    f.write_text(json.dumps(asst("a", text="REPORT " + "x" * (S.TAIL_BYTES + 1000))) + "\n")

    class IO:
        def session_file(self):
            return str(f)
    assert J.last_report(IO()).startswith("REPORT ")


def test_wait_ladder():
    assert RL.next_wait_s(None, 2) == (RL.DEFAULT_WAIT_S, 2)
    assert RL.next_wait_s(3600, 4) == (3600 + RL.BUFFER_S, 0)
    assert RL.next_wait_s(10, 0) == (RL.MIN_WAIT_S, 0)
    assert RL.next_wait_s(10 ** 6, 0) == (RL.MAX_WAIT_S, 0)
    assert RL.next_wait_s(-5, 0) == (300, 1) and RL.next_wait_s(-5, 99) == (RL.MAX_WAIT_S, 100)
    assert RL.next_wait_s(float("nan"), "x") == (RL.DEFAULT_WAIT_S, 0)


# ── occupancy ────────────────────────────────────────────────────────────────────────────────
def test_busy_legs():
    rows = [(10, "claude -p x --resume sid-1"), (11, "grep sid-1 log"), (12, "claude --continue"),
            (13, "node /opt/lib/claude-code/cli.js"), (14, "vim f")]
    occ = B.judge(session_id="sid-1", worktree="/w/t", rows=rows, cwds={12: "/w/t/sub", 13: "/else"},
                  transcript_idle_s=900)
    assert occ.state == B.BUSY and occ.pids == (10, 12)
    assert B.judge(session_id="sid-1", worktree="/w/t", rows=[(14, "vim")], cwds={}, transcript_idle_s=900).free
    assert B.judge(session_id="sid-1", worktree="/w/t", rows=None, cwds={}, transcript_idle_s=900).state == B.UNKNOWN
    assert B.judge(session_id="sid-1", worktree="/w/t", rows=None, cwds={}, transcript_idle_s=5).state == B.BUSY
    own = B.judge(session_id="s", worktree="/w", rows=[], cwds={}, transcript_idle_s=5, last_uuid="u9", own_uuid="u9")
    assert own.free                                                     # the watchdog's own turn wrote it
    assert B.judge(session_id="s", worktree="/w", rows=[(1, "claude -p --resume s2")], cwds={},
                   transcript_idle_s=None).free                          # not a substring match
    assert B.parse_ps("  10 claude -p\nbad\n") == [(10, "claude -p")] and B.parse_ps(None) is None


# ── watchdog: pure decisions ─────────────────────────────────────────────────────────────────
FREE = B.Occupancy(B.FREE)
LIM = W.Limits(poll_s=1, nudge_idle_s=600, own_nudge_s=60, active_min_s=3600, unknown_max_s=100)


def dec(st, *, idle=0.0, marker=None, occ=FREE, kick="", c=None, have=True, mono=0.0):
    return W.decide(marker=marker, occ=occ, have_transcript=have, st=st, idle_s=idle, kick=kick,
                    c=c or W.Counters(), now=T0, mono=mono, lim=LIM)


def test_decide_table():
    ended = S.SessionState(S.ENDED, uuid="a")
    assert dec(ended, marker=("done", "x")).kind == W.EXIT
    assert dec(ended, idle=10 ** 6, occ=B.Occupancy(B.BUSY, (1,), ("pid 1",))).kind == W.POLL
    assert dec(ended, have=False).kind == W.POLL
    assert dec(ended, kick="repair").kind == W.RESUME
    assert dec(ended, idle=599).kind == W.POLL and dec(ended, idle=600).kind == W.RESUME
    assert dec(ended, idle=60, c=W.Counters(own_last_uuid="a")).kind == W.RESUME     # own turn: quick nudge
    active = S.SessionState(S.ACTIVE, uuid="b")
    assert dec(active, idle=3599).kind == W.POLL and dec(active, idle=3600).kind == W.RESUME
    assert dec(S.SessionState(S.AUTH, detail="401")).kind == W.BLOCK
    assert dec(S.SessionState(S.FATAL, detail="too long")).kind == W.BLOCK
    t = dec(S.SessionState(S.TRANSIENT), c=W.Counters(transient_n=9))
    assert t.kind == W.SLEEP_RESUME and t.until == T0 + timedelta(seconds=1800) and t.transient_n == 10


def test_decide_limited_uses_the_reset_and_does_not_count():
    a = dec(S.SessionState(S.LIMITED, resets_at=T0 + timedelta(hours=1)), c=W.Counters(backoff_n=3))
    assert a.kind == W.SLEEP_RESUME and a.until == T0 + timedelta(seconds=3600 + RL.BUFFER_S)
    assert a.backoff_n == 0 and a.counts is False
    stale = dec(S.SessionState(S.LIMITED, resets_at=T0 - timedelta(hours=1)), c=W.Counters(backoff_n=1))
    assert stale.until == T0 + timedelta(seconds=900) and stale.backoff_n == 2


def test_decide_unknown_occupancy_is_bounded():
    unk = B.Occupancy(B.UNKNOWN, (), ("no ps",))
    st = S.SessionState(S.ENDED, uuid="a")
    assert dec(st, occ=unk, idle=10 ** 6, c=W.Counters(unknown_since=0.0), mono=99).kind == W.POLL
    assert dec(st, occ=unk, c=W.Counters(unknown_since=0.0), mono=100).kind == W.BLOCK


# ── watchdog loop with a fake world ──────────────────────────────────────────────────────────
class FakeIO:
    """A scripted session: ``turns`` is a list of callables run on each resume; each returns the new
    SessionState (or None = nothing changed) and may set a marker."""

    def __init__(self, st, turns=(), occ=FREE, idle=10 ** 6, path="/t.jsonl"):
        self.st, self.turns, self.occ, self.idle, self.path = st, list(turns), occ, idle, path
        self.mk, self.t, self.slept, self.prompts, self.events = None, T0, [], [], []

    def marker(self):
        return self.mk

    def write_marker(self, kind, note):
        self.mk = (kind, note)

    def occupancy(self, c):
        return self.occ

    def state(self):
        return self.st, self.path

    def idle_s(self, path):
        return self.idle

    def run_turn(self, prompt):
        self.prompts.append(prompt)
        new = self.turns.pop(0)(self) if self.turns else None
        if new is not None:
            self.st = new
        return 0

    def log(self, event, **fields):
        self.events.append(event)

    def now(self):
        return self.t

    def mono(self):
        return (self.t - T0).total_seconds()

    def wall(self):
        return self.mono()

    def sleep(self, s):
        self.slept.append(s)
        self.t += timedelta(seconds=s)


def finish(io):
    io.mk = ("done", "all good")
    return S.SessionState(S.ENDED, uuid="z")


def test_loop_sleeps_through_a_usage_limit_then_resumes_and_finishes():
    st = S.SessionState(S.LIMITED, resets_at=T0 + timedelta(minutes=30), uuid="l1")
    io = FakeIO(st, turns=[finish])
    dog = W.Watchdog(io, "continue", lim=LIM)
    assert dog.run() == "done: all good"
    assert io.t >= T0 + timedelta(minutes=32) and max(io.slept) <= W.MAX_SLEEP_CHUNK_S
    assert dog.c.rounds == 0 and io.prompts and "usage limit" in io.prompts[0]


def test_loop_blocks_after_resumes_that_change_nothing():
    io = FakeIO(S.SessionState(S.ENDED, uuid="a"), turns=[lambda io: None] * 5)
    reason = W.Watchdog(io, "continue", lim=LIM).run()
    assert reason.startswith("blocked:") and "changed nothing" in reason and len(io.prompts) == 3


def test_loop_never_resumes_a_session_someone_else_runs():
    io = FakeIO(S.SessionState(S.ENDED, uuid="a"), occ=B.Occupancy(B.BUSY, (7,), ("pid 7",)))
    dog = W.Watchdog(io, "continue", lim=LIM)
    for _ in range(5):
        assert dog.step() is None
    assert io.prompts == []


def test_loop_drops_its_resume_when_someone_resumes_by_hand_during_a_wait():
    io = FakeIO(S.SessionState(S.TRANSIENT, uuid="t1"))
    real_sleep = io.sleep

    def sleep(s):
        real_sleep(s)
        io.st = S.SessionState(S.ACTIVE, uuid="manual")
    io.sleep = sleep
    dog = W.Watchdog(io, "continue", lim=LIM)
    assert dog.step() is None and io.prompts == [] and "wait_interrupted" in io.events


def test_max_rounds_is_a_hard_bound():
    turns = [lambda io, i=i: S.SessionState(S.ENDED, uuid="r%d" % i) for i in range(10)]
    io = FakeIO(S.SessionState(S.ENDED, uuid="a"), turns=turns)
    reason = W.Watchdog(io, "continue", lim=W.Limits(poll_s=1, nudge_idle_s=1, own_nudge_s=1, max_rounds=4)).run()
    assert "4 resume rounds" in reason and len(io.prompts) == 4 and io.mk[0] == W.BLOCKED


BOUNDED = W.Limits(poll_s=30, max_busy_s=3600, no_transcript_max_s=1800, max_limited_s=86400)


def run_bounded(io, max_ticks=100000):
    dog = W.Watchdog(io, "continue", lim=BOUNDED)
    for _ in range(max_ticks):
        why = dog.step()
        if why:
            return why, dog
    raise AssertionError("the watchdog did not stop within %d ticks" % max_ticks)


def test_no_transcript_is_bounded():
    io = FakeIO(S.SessionState(S.EMPTY), path=None)
    why, _ = run_bounded(io)
    assert why.startswith("blocked:") and "no session transcript" in why and io.prompts == []
    assert timedelta(seconds=1800) <= io.t - T0 < timedelta(seconds=1900)
    io = FakeIO(S.SessionState(S.EMPTY), path="/t.jsonl")                  # exists but empty
    assert "no session transcript" in run_bounded(io)[0]


def test_a_usage_limit_that_never_lifts_ends_in_blocked():
    n = iter(range(10 ** 6))
    again = (lambda io: S.SessionState(S.LIMITED, resets_at=io.t - timedelta(hours=1), uuid="l%d" % next(n)))
    io = FakeIO(S.SessionState(S.LIMITED, resets_at=T0 - timedelta(hours=1), uuid="l"), turns=[again] * 1000)
    why, dog = run_bounded(io)
    assert why.startswith("blocked:") and "has not lifted" in why and dog.c.rounds == 0
    assert io.t - T0 >= timedelta(seconds=86400)


def test_a_job_that_works_between_usage_limits_is_not_blocked():
    """Each resumed turn works for hours and then hits the limit again: that is progress."""
    n = iter(range(10 ** 6))

    def work_then_limit(io):
        io.t += timedelta(hours=4)
        k = next(n)
        if k == 20:
            return finish(io)
        return S.SessionState(S.LIMITED, resets_at=io.t + timedelta(hours=5), uuid="w%d" % k)
    io = FakeIO(S.SessionState(S.LIMITED, resets_at=T0 + timedelta(hours=5), uuid="l"), turns=[work_then_limit] * 100)
    why, dog = run_bounded(io)
    assert why == "done: all good" and io.t - T0 > timedelta(hours=150)     # >> max_limited_s (24 h)


def test_a_laptop_sleeping_through_a_short_turn_is_not_work():
    """The turn length is monotonic: wall time jumping (sleep) does not reset the usage-limit bound."""
    n = iter(range(10 ** 6))
    io = FakeIO(S.SessionState(S.LIMITED, resets_at=T0 - timedelta(hours=1), uuid="l"))
    io.wall_jump = 0.0
    io.wall = lambda: io.mono() + io.wall_jump

    def short_turn_long_sleep(io):
        io.wall_jump += 4 * 3600                           # the lid was closed; no work happened
        return S.SessionState(S.LIMITED, resets_at=io.t - timedelta(hours=1), uuid="s%d" % next(n))
    io.turns = [short_turn_long_sleep] * 1000
    why, _ = run_bounded(io)
    assert "has not lifted" in why


def test_flickering_occupancy_does_not_unbound_the_no_transcript_wait():
    io = FakeIO(S.SessionState(S.EMPTY), path=None)
    flip = iter(range(10 ** 7))
    io.occupancy = lambda c: FREE if next(flip) % 2 else B.Occupancy(B.UNKNOWN, (), ("ps flaked",))
    why, _ = run_bounded(io)
    assert "no session transcript" in why


def test_busy_for_too_long_ends_in_blocked():
    io = FakeIO(S.SessionState(S.ENDED, uuid="a"), occ=B.Occupancy(B.BUSY, (7,), ("pid 7",)))
    why, _ = run_bounded(io)
    assert why.startswith("blocked:") and "pid 7" in why and io.prompts == []
    assert io.t - T0 >= timedelta(seconds=3600)


# ── jobs: pure verification ──────────────────────────────────────────────────────────────────
def test_verdict():
    assert J.verdict(dirty=False, branch_now="d/1", branch="d/1", commits=2) == (J.VERIFIED, [])
    assert J.verdict(dirty=False, branch_now="d/1", branch="d/1", commits=0) == (J.NO_CHANGE, [])
    r, p = J.verdict(dirty=True, branch_now="", branch="d/1", commits=1)
    assert r == J.UNVERIFIED and len(p) == 2
    assert J.verdict(dirty=None, branch_now="d/1", branch="d/1", commits=1)[0] == J.UNVERIFIED


# ── jobs end to end with a fake claude ───────────────────────────────────────────────────────
FAKE_CLAUDE = textwrap.dedent('''\
    import json, os, re, subprocess, sys, uuid
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1]
    sid = args[args.index("--session-id") + 1] if "--session-id" in args else args[args.index("--resume") + 1]
    first = "--session-id" in args
    mode = os.environ["FAKE_MODE"]
    jid = re.search(r"--id (\\S+)", prompt).group(1)
    tdir = os.path.join(os.environ["HARNESS_CLAUDE_CONFIG_DIR"], "projects", "k")
    os.makedirs(tdir, exist_ok=True)
    def say(text):
        with open(os.path.join(tdir, sid + ".jsonl"), "a") as f:
            f.write(json.dumps({"type": "user", "uuid": str(uuid.uuid4()), "message": {"content": prompt}}) + "\\n")
            f.write(json.dumps({"type": "assistant", "uuid": str(uuid.uuid4()),
                                "message": {"stop_reason": "end_turn", "content": [{"type": "text", "text": text}]}}) + "\\n")
    def git(*a):
        subprocess.run(["git", *a], check=True, capture_output=True)
    def done():
        subprocess.run([sys.executable, "-m", "harness", "dispatch", "done", "--id", jid, "--note", "finished"],
                       check=True, capture_output=True)
    if mode == "work" or (mode == "nudge" and not first):
        open("feature.txt", "w").write("x")
        git("add", "feature.txt"); git("commit", "-qm", "feature")
        done(); say("REPORT: feature added")
    elif mode == "nudge":
        say("I think I am finished")                      # forgot the finish command
    elif mode == "hang":                                   # a tool child that outlives the turn
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        open(os.environ["FAKE_PIDFILE"], "w").write(str(child.pid))
        import time; time.sleep(60)
    elif mode == "dirty":
        if first:
            open("feature.txt", "w").write("x"); open("stray.txt", "w").write("y")
            git("add", "feature.txt"); git("commit", "-qm", "feature")
            done(); say("done (left a stray file)")
        else:
            git("add", "stray.txt"); git("commit", "-qm", "stray")
            done(); say("REPORT: cleaned up")
    print(json.dumps({"result": "ok", "session_id": sid}))
''')


@pytest.fixture
def world(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (["init", "-q", "-b", "main"], ["config", "user.email", "dev@example.com"],
                 ["config", "user.name", "Dev"], ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
    (repo / "a.txt").write_text("a")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True, capture_output=True)
    fake = tmp_path / "claude"
    fake.write_text("#!%s\n%s" % (sys.executable, FAKE_CLAUDE))
    fake.chmod(0o755)
    env = {"HARNESS_DISPATCH_DIR": str(tmp_path / "jobs"), "HARNESS_CLAUDE_BIN": str(fake),
           "HARNESS_CLAUDE_CONFIG_DIR": str(tmp_path / "cc"), "HARNESS_WATCH_POLL_S": "0.05",
           "HARNESS_WATCH_NUDGE_IDLE_S": "0.2", "HARNESS_DISPATCH_WORKTREE_ROOT": str(tmp_path / "wts"),
           "PYTHONPATH": ROOT}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    return str(repo)


def run_job(repo, mode, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", mode)
    cfg = C.load()
    job = J.create(cfg, repo=repo, task="Add a feature file.")
    return J.drive(cfg, job["id"]), job


def test_job_verified(world, monkeypatch):
    out, job = run_job(world, "work", monkeypatch)
    assert out["result"] == J.VERIFIED and out["commits"] == 1 and "REPORT: feature added" in out["report"]
    assert job["branch"].startswith("dispatch/") and os.path.isfile(os.path.join(job["worktree"], "feature.txt"))
    assert subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=world, capture_output=True,
                          text=True).stdout.strip() == "main"                 # the main checkout untouched


def test_job_nudged_when_the_session_forgets_to_finish(world, monkeypatch):
    out, _ = run_job(world, "nudge", monkeypatch)
    assert out["result"] == J.VERIFIED and out["rounds"] == 1


def test_job_dirty_done_gets_a_repair_round(world, monkeypatch):
    out, job = run_job(world, "dirty", monkeypatch)
    assert out["result"] == J.VERIFIED and out["commits"] == 2
    events = [json.loads(x)["event"] for x in open(os.path.join(C.load().path("HARNESS_DISPATCH_DIR"),
                                                                 job["id"], "events.jsonl"))]
    assert "repair" in events


def test_cli_markers_and_status(world, monkeypatch, capsys):
    cfg = C.load()
    job = J.create(cfg, repo=world, task="t")
    assert J.main(["block", "--id", job["id"], "--reason", "need the owner"]) == 0
    assert J.read_marker(J.job_dir(cfg, job["id"]))[0] == W.BLOCKED
    assert J.main(["status"]) == 0 and job["id"] in capsys.readouterr().out
    assert J.main(["done", "--id", "../x", "--note", "n"]) == 2
    assert J.main(["done", "--id", "nope", "--note", "n"]) == 2


def test_first_turn_that_cannot_start_blocks_at_once(world, monkeypatch, tmp_path):
    monkeypatch.setenv("HARNESS_CLAUDE_BIN", str(tmp_path / "no-such-claude"))
    out, _ = run_job(world, "work", monkeypatch)
    assert out["result"] == W.BLOCKED and "could not start" in out["marker"] and out["rounds"] == 0


def test_a_turn_that_times_out_is_stopped_with_its_children(world, monkeypatch, tmp_path):
    pidfile = tmp_path / "child.pid"
    monkeypatch.setenv("FAKE_PIDFILE", str(pidfile))
    monkeypatch.setenv("HARNESS_AGENT_TIMEOUT_S", "2")
    monkeypatch.setenv("HARNESS_KILL_GRACE_S", "0.5")
    out, job = run_job(world, "hang", monkeypatch)
    assert out["result"] == W.BLOCKED and "timed out" in out["marker"]
    child = int(pidfile.read_text())
    deadline = time.time() + 5
    while time.time() < deadline:
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(child, 0)
    events = [json.loads(x)["event"] for x in open(os.path.join(J.job_dir(C.load(), job["id"]), "events.jsonl"))]
    assert "turn_timeout" in events


def test_a_crashing_driver_still_writes_an_outcome_and_notifies(world, monkeypatch, tmp_path):
    seen = tmp_path / "notified"
    note = tmp_path / "notify.sh"
    note.write_text("#!/bin/sh\ncp \"$1\" %s\n" % seen)
    note.chmod(0o755)
    monkeypatch.setenv("HARNESS_DISPATCH_NOTIFY_CMD", str(note))

    def boom(job):
        raise RuntimeError("disk on fire")
    monkeypatch.setattr(J, "inspect_worktree", boom)
    out, _ = run_job(world, "work", monkeypatch)
    assert out["result"] == J.CRASHED and "disk on fire" in out["problems"][0]
    assert json.loads(seen.read_text())["result"] == J.CRASHED


def test_an_unreadable_worktree_gets_no_repair_rounds(world, monkeypatch):
    monkeypatch.setattr(J, "inspect_worktree", lambda job: (J.UNVERIFIED, [J.CANNOT_READ], 0))
    out, job = run_job(world, "work", monkeypatch)
    events = [json.loads(x)["event"] for x in open(os.path.join(J.job_dir(C.load(), job["id"]), "events.jsonl"))]
    assert out["result"] == J.UNVERIFIED and "repair" not in events


def test_resume_refuses_while_a_driver_runs(world, monkeypatch, capsys):
    import fcntl
    cfg = C.load()
    job = J.create(cfg, repo=world, task="t")
    d = J.job_dir(cfg, job["id"])
    with open(os.path.join(d, "driver.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        J.write_marker(d, W.STOPPED, "stopped by a person")
        assert J.main(["resume", "--id", job["id"], "--note", "go on"]) == 1
        assert "still running" in capsys.readouterr().err
        assert J.read_marker(d)[0] == W.STOPPED and not os.path.exists(os.path.join(d, "kick"))
    assert not J.driver_running(d)


def test_a_resumed_job_knows_its_own_last_turn(world, monkeypatch):
    """A new driver must not take the transcript its predecessor just wrote for somebody else's work."""
    out, job = run_job(world, "work", monkeypatch)
    cfg = C.load()
    assert out["result"] == J.VERIFIED
    io = J.JobIO(cfg, J.load_job(cfg, job["id"]))
    seen = []
    monkeypatch.setattr(J, "_watch_and_verify", lambda c, j, i, dog: seen.append(dog.c) or (J.VERIFIED, "", [], 1))
    J.drive(cfg, job["id"], io)
    assert io.occupancy(seen[0]).free and not io.occupancy(W.Counters()).free


def test_a_note_for_the_session_is_repeated_until_a_turn_really_ran():
    io = FakeIO(S.SessionState(S.ENDED, uuid="a"), turns=[lambda io: None, finish])
    dog = W.Watchdog(io, "continue", lim=LIM, kick="the reviewer wants blue")
    assert dog.run() == "done: all good"
    assert len(io.prompts) == 2 and all("the reviewer wants blue" in p for p in io.prompts) and dog.kick == ""
