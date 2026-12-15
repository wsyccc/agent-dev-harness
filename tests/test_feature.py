import pytest

from harness.dispatch.agents import AgentResult, last_json_block
from harness.dispatch.feature import orchestrator, schema, state
from harness.dispatch.feature.executor import Executor
from harness.review.reviewloop import ReviewLoop, is_clean, pr_number

REPO = "org/app"


class FakeHost:
    self_login = "bot"

    def __init__(self):
        self.feedback, self.threads, self.decision = [], [], None
        self.commit_ts, self.reviewer_ts = 100.0, 200.0

    def collect_feedback(self, repo, pr, since_ts):
        return [f for f in self.feedback if f.get("ts", 1e9) > since_ts]

    def review_state(self, repo, pr):
        return self.threads, self.decision

    def latest_commit_ts(self, repo, pr):
        return self.commit_ts

    def latest_reviewer_ts(self, repo, pr):
        return self.reviewer_ts


class FakeRunner:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def spawn(self, prompt, *, cwd, role, task, session_id=None):
        self.calls.append({"role": role, "task": task, "session_id": session_id, "prompt": prompt})
        return self.results.pop(0) if self.results else AgentResult(True, {}, session_id="s-new")


class FakeGit:
    def __init__(self, *results):
        self.results, self.calls = list(results), []

    def commit_push(self, repo_dir, branch, message, paths=None):
        self.calls.append((branch, message, paths))
        return self.results.pop(0) if self.results else {"pushed": True, "push_failed": False}


@pytest.fixture
def sp(tmp_path):
    p = str(tmp_path / "feature_state.json")
    state.init(p, "csv-export", repos=[REPO], card_id="42", branch="feature/42")
    state.merge(p, {"feature_pr": {REPO: "https://example.com/org/app/pull/7"},
                    "tasks": [{"id": "T1", "title": "parser", "status": "review"},
                              {"id": "T2", "title": "ui", "status": "pending"}],
                    "current_task": "T1", "status": "task_impl"})
    return p


DIRS = {REPO: "/tmp/does-not-matter"}


# ── pure parts ─────────────────────────────────────────────────────────────────────────────────
def test_is_clean():
    assert is_clean([], "APPROVED")[0]
    assert is_clean([{"isResolved": True}], None)[0]
    assert not is_clean([{"isResolved": False}], None)[0]
    assert not is_clean([], "CHANGES_REQUESTED")[0]
    assert is_clean([{"isResolved": False}], "APPROVED")[0]


def test_pr_number_and_json_block():
    assert pr_number("https://x/pull/984/") == "984" and pr_number("12") == "12"
    assert last_json_block('x\n```json\n{"a":1}\n```\n```json\n{"b":2}\n```') == {"b": 2}
    assert last_json_block("no block") == {}


def test_decide_is_pure_and_total():
    assert orchestrator.decide({"status": "discussing"})["action"] == "await_human"
    assert orchestrator.decide({"status": "task_impl", "tasks": []})["action"] == "feature_done"
    assert orchestrator.decide({"status": "task_impl", "tasks": [{"id": "x", "status": "impl"}]}) \
        == {"action": "spawn_impl", "task": "x"}
    assert orchestrator.decide({"status": "weird"})["action"] == "halt"


def test_next_pending_never_moves_backwards():
    st = {"current_task": "T2", "tasks": [{"id": "T1", "status": "review"}, {"id": "T2", "status": "clean"},
                                          {"id": "T3", "status": "pending"}]}
    assert state.next_pending_task(st)["id"] == "T3"


# ── review loop ────────────────────────────────────────────────────────────────────────────────
def test_waits_until_reviewer_saw_latest_push(sp):
    host = FakeHost()
    host.reviewer_ts = 50.0  # older than the latest commit
    r = ReviewLoop(host, FakeRunner()).tick(sp, kind="impl", repo_dirs=DIRS)
    assert r["action"] == "waiting" and "not reviewed" in r["not_clean"][REPO]


def test_clean_advances_task(sp):
    r = ReviewLoop(FakeHost(), FakeRunner()).tick(sp, kind="impl", repo_dirs=DIRS)
    assert r == {"action": "advanced", "task": "T1", "to": "clean"}
    assert state.load(sp)["tasks"][0]["status"] == "clean"


def test_feedback_spawns_respond_resuming_b_and_moves_watermark(sp):
    state.merge(sp, {"session_ids": {"B": "s-b"}})
    host = FakeHost()
    host.feedback = [{"kind": "inline", "id": 1, "author": "rev", "path": "a.py", "line": 3, "body": "nit"}]
    runner = FakeRunner(AgentResult(True, {"applied": 1, "escalate": []}, session_id="s-b2"))
    r = ReviewLoop(host, runner).tick(sp, kind="impl", repo_dirs=DIRS, now_iso="2026-01-01T00:00:00+00:00")
    st = state.load(sp)
    assert r["action"] == "responded" and runner.calls[0]["session_id"] == "s-b"
    assert st["review_rounds"] == 1 and st["pr_since_ts"][REPO].startswith("2026-01-01")
    assert st["session_ids"]["B"] == "s-b2"
    assert schema.REPLY_MARKER in runner.calls[0]["prompt"]


def test_rate_limited_respond_is_not_a_round_and_keeps_watermark(sp):
    host = FakeHost()
    host.feedback = [{"kind": "comment", "id": 1, "author": "rev", "body": "x"}]
    ReviewLoop(host, FakeRunner(AgentResult(False, rate_limited=True))).tick(sp, kind="impl", repo_dirs=DIRS)
    st = state.load(sp)
    assert st["review_rounds"] == 0 and st["pr_since_ts"] == {}


def test_forgotten_unresolved_thread_is_fed_back(sp):
    host = FakeHost()
    host.threads = [{"isResolved": False, "id": 9, "author": "rev", "path": "b.py", "line": 1, "body": "left"},
                    {"isResolved": False, "id": 10, "author": "bot", "body": "own thread"}]
    runner = FakeRunner()
    r = ReviewLoop(host, runner).tick(sp, kind="impl", repo_dirs=DIRS)
    assert r["action"] == "responded" and r["feedback_count"] == 1


def test_stall_escalates_after_bound(sp):
    host = FakeHost()
    host.decision = "CHANGES_REQUESTED"
    loop = ReviewLoop(host, FakeRunner())
    for _ in range(schema.MAX_REVIEW_STALL_TICKS - 1):
        assert loop.tick(sp, kind="impl", repo_dirs=DIRS)["action"] == "waiting"
    assert loop.tick(sp, kind="impl", repo_dirs=DIRS)["action"] == "needs_human"
    assert state.load(sp)["status"] == "needs_human"


def test_round_bound(sp):
    state.merge(sp, {"review_rounds": schema.MAX_REVIEW_ROUNDS})
    assert ReviewLoop(FakeHost(), FakeRunner()).tick(sp, kind="impl", repo_dirs=DIRS)["action"] == "needs_human"


def test_escalation_goes_to_arbiter_then_apply(sp):
    host = FakeHost()
    host.feedback = [{"kind": "inline", "id": 1, "author": "rev", "body": "use a different storage engine"}]
    runner = FakeRunner(
        AgentResult(True, {"escalate": [{"point": "storage", "b_view": "keep", "design_view": "keep"}]},
                    session_id="s1"),
        AgentResult(True, {"verdict": "keep current engine", "rationale": "design 3.2"}),
        AgentResult(True, {}, session_id="s2"))
    r = ReviewLoop(host, runner).tick(sp, kind="impl", repo_dirs=DIRS)
    assert [c["role"] for c in runner.calls] == ["B", "C", "B"]
    assert "keep current engine" in runner.calls[2]["prompt"]
    assert r["escalated"] == 1 and state.load(sp)["review_rounds"] == 1   # still one round


# ── executor ───────────────────────────────────────────────────────────────────────────────────
def test_push_rejection_feeds_hook_output_back_then_escalates(sp):
    state.set_task_status(sp, state.load(sp), "T1", "impl")
    rejected = {"pushed": False, "push_failed": True, "push_error": "mypy: error in parser.py"}
    runner = FakeRunner()
    ex = Executor(runner, ReviewLoop(FakeHost(), runner), git=FakeGit(rejected, rejected, rejected))
    assert ex.step(sp, repo_dirs=DIRS)["action"] == "impl_push_rejected"
    ex.step(sp, repo_dirs=DIRS)
    assert "mypy: error in parser.py" in runner.calls[1]["prompt"]
    assert runner.calls[1]["session_id"] == "s-new"                    # retry resumes B
    assert ex.step(sp, repo_dirs=DIRS)["action"] == "needs_human"


def test_full_happy_path_to_feature_done(sp):
    runner = FakeRunner()
    ex = Executor(runner, ReviewLoop(FakeHost(), runner), git=FakeGit())
    actions = [ex.step(sp, repo_dirs=DIRS)["action"] for _ in range(7)]
    assert actions == ["advanced", "advanced_task", "planned", "implemented", "advanced", "feature_done",
                       "finalized"]
    assert state.load(sp)["status"] == "feature_done"
