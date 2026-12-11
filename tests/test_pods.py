from harness.pods import occupancy as O
from harness.pods import scheduler as S


def T(tid, status="queued", deps=None, order=0, **kw):
    return dict(ticket=tid, status=status, depends_on=deps, order=order, **kw)


# ── scheduler.plan ─────────────────────────────────────────────────────────────────────────────
def test_independent_tickets_run_in_parallel_up_to_idle_pods():
    p = S.plan([T("1", order=2), T("2", order=1), T("3", order=3)], 2)
    assert [d["ticket"] for d in p["dispatch"]] == ["2", "1"]
    assert p["ready_no_pod"] == ["3"]


def test_dependant_waits_for_merge_then_starts_from_its_own_base():
    tickets = [T("1", "awaiting_review"), T("2", deps="1", **{"from": "release/next"})]
    assert S.plan(tickets, 4)["waiting"] == ["2"]
    tickets[0]["status"] = "merged"
    assert S.plan(tickets, 4)["dispatch"] == [{"ticket": "2", "from": "release/next"}]


def test_failed_or_missing_prerequisite_blocks():
    p = S.plan([T("1", "needs_human"), T("2", deps=["1"]), T("3", deps="404")], 4)
    reasons = {b["ticket"]: b["reason"] for b in p["newly_blocked"]}
    assert "failed" in reasons["2"] and "unknown" in reasons["3"]


def test_cycle_is_fatal_and_reported_with_path():
    p = S.plan([T("1", deps="3"), T("2", deps="1"), T("3", deps="2")], 4)
    assert p["cycle"][0] == p["cycle"][-1] and set(p["cycle"]) == {"1", "2", "3"}
    assert p["dispatch"] == []


def test_deep_chain_has_no_recursion_limit():
    tickets = [T(str(i), deps=str(i - 1) if i else None) for i in range(5000)]
    assert S.detect_cycle(tickets) is None


def test_all_settled():
    assert S.plan([T("1", "merged"), T("2", "blocked")], 1)["all_settled"] is True


class FakeFleet:
    def __init__(self, pods, states=None, launch_ok=True):
        self.pods, self.states, self.launch_ok = pods, states or {}, launch_ok
        self.launched, self.notes = [], []

    def idle_pods(self, exclude):
        return [p for p in self.pods if p not in exclude]

    def launch(self, ticket, pod, base):
        self.launched.append((ticket, pod, base))
        return self.launch_ok

    def pr_states(self, ticket):
        return self.states.get(ticket["ticket"], {})

    def notify(self, message):
        self.notes.append(message)


def test_run_once_end_to_end():
    q = {"queue": [T("1", "dispatched", pod="p1", prs={"org/app": "u"}), T("2", deps="1"), T("3")]}
    io = FakeFleet(["p1", "p2"], states={"1": {"org/app": "MERGED"}})
    S.run_once(q, io)
    st = {t["ticket"]: t for t in q["queue"]}
    assert st["1"]["status"] == "merged"
    assert {(t, p) for t, p, _ in io.launched} == {("2", "p1"), ("3", "p2")}
    assert st["2"]["status"] == st["3"]["status"] == "dispatched"


def test_launch_failure_is_recorded_not_lost():
    q = {"queue": [T("1")]}
    io = FakeFleet(["p1"], launch_ok=False)
    S.run_once(q, io)
    assert q["queue"][0]["status"] == "launch_failed" and io.notes


# ── occupancy ──────────────────────────────────────────────────────────────────────────────────
FREE = O.LiveProbe(False, "no agent")


def test_occupancy_status_leg():
    assert O.decide({"status": "idle"}, FREE).occupied is False
    assert O.decide({}, FREE).occupied is False                      # missing status = idle
    assert O.decide({"status": "awaiting_plan"}, FREE).kind == O.KIND_ACTIVE
    assert O.decide({"status": "needs_human"}, FREE).kind == O.KIND_BUSY_STATUS
    assert O.decide(None, FREE).kind == O.KIND_UNREADABLE           # unreadable = occupied


def test_occupancy_process_leg_and_rc():
    live = O.LiveProbe(True, "pid 42 cwd in pod")
    unsure = O.LiveProbe(True, "cwd not readable", certain=False)
    assert O.decide({"status": "done"}, live).kind == O.KIND_LIVE_AGENT
    assert O.decide({"status": "done"}, unsure).kind == O.KIND_PROBE_UNCERTAIN
    assert [O.live_agent_rc(p) for p in (FREE, live, unsure)] == [0, 3, 4]
