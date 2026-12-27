"""models.structured: shapes, finding the answer, one re-ask with reasons, failures without a value."""
import json

import pytest

from harness.models import chain as M
from harness.models import structured as S

SHAPE = {"title": str, "severity": ("low", "high"), "tags?": [str]}
GOOD = {"title": "x", "severity": "low"}


class Fake:
    """Engine that gives the next answer each time (a str = text, an Outcome = as is)."""

    def __init__(self, *answers, name="fake"):
        self.name, self.answers, self.prompts = name, list(answers), []

    def run(self, prompt, *, cwd, timeout_s):
        self.prompts.append(prompt)
        a = self.answers.pop(0)
        return a if isinstance(a, M.Outcome) else M.Outcome(M.OK, text=a)


def ask(engine, *more, **kw):
    return S.ask_structured("Triage this.", [engine, *more], SHAPE, purpose="t", **kw)


@pytest.mark.parametrize("value,shape,bad", [
    (GOOD, SHAPE, []),
    (dict(GOOD, tags=None), SHAPE, []),
    (dict(GOOD, extra=1), SHAPE, []),
    (dict(GOOD, tags=["a", 1]), SHAPE, ["tags[1]"]),
    ({"severity": "mid"}, SHAPE, ["title", "severity"]),
    ({"n": True}, {"n": int}, ["n"]),
    ({"n": 1.5}, {"n": int}, ["n"]),
    ({"n": 1}, {"n": float}, []),
    ({"n": float("nan")}, {"n": float}, ["n"]),
    ({"n": 1}, {"n": (True, False)}, ["n"]),                    # 1 == True in Python, not in JSON
    ({"a": {"b": "x"}}, {"a": {"b": int}}, ["a.b"]),
    ({"a": None}, {"a": object}, []),
    ([], {"a": int}, ["the answer"]),
])
def test_problems(value, shape, bad):
    assert [p.split(":")[0] for p in S.problems(value, shape)] == bad


def test_a_wrong_shape_is_the_callers_bug():
    with pytest.raises(ValueError):
        S.problems({"a": 1}, {"a": "int"})
    with pytest.raises(ValueError):
        S.ask_structured("p", [], {"a?": int}, purpose="t")


def test_the_last_matching_object_is_the_answer():
    text = 'e.g. {"title": "example"}: ```json\n{"title": "real", "in": {"title": "inner"}}\n``` {broken {"n": 1}'
    assert S.find_object(text, ["title"])["title"] == "real"
    assert S.find_object("no json { here", ["title"]) is None and S.find_object("", ["a"]) is None


def test_good_answer_is_asked_once():
    e = Fake("Sure: " + json.dumps(GOOD))
    r = ask(e)
    assert (r.ok, r.value, r.kind, r.engine, len(r.receipts)) == (True, GOOD, "", "fake", 1)
    assert "Triage this." in e.prompts[0] and '"tags (optional)"' in e.prompts[0]


def test_wrong_value_is_reasked_with_the_reason():
    e = Fake(json.dumps(dict(GOOD, severity="urgent")), json.dumps(GOOD))
    r = ask(e)
    assert r.ok and len(e.prompts) == 2
    assert "severity: must be one of" in e.prompts[1] and "urgent" in e.prompts[1]


def test_prose_is_reasked_and_then_fails_without_a_value():
    e = Fake("I think it is fine.", "Really.")
    r = ask(e)
    assert (r.ok, r.value, r.kind, len(e.prompts)) == (False, None, S.INVALID, 2)
    assert "title, severity" in r.errors[0]


def test_retries_zero_and_bounded():
    bad = json.dumps(dict(GOOD, severity="?"))
    e = Fake(bad, bad, bad, bad)
    assert ask(e, retries=0).kind == S.INVALID and len(e.prompts) == 1
    assert ask(e, retries=2).kind == S.INVALID and len(e.prompts) == 4


def test_callers_check_is_a_reason_too():
    e = Fake(json.dumps(GOOD), json.dumps(dict(GOOD, title="long enough")))
    r = ask(e, check=lambda v: "title: too short" if len(v["title"]) < 3 else None)
    assert r.ok and r.value["title"] == "long enough" and "title: too short" in e.prompts[1]


def test_no_engine_is_not_reasked():
    e = Fake(M.Outcome(M.TIMEOUT), json.dumps(GOOD))
    r = ask(e)
    assert (r.kind, r.value, len(e.prompts)) == (S.UNAVAILABLE, None, 1) and "timeout" in r.errors[0]


def test_interrupted_stays_stopped():
    e = Fake(M.Outcome(M.CANCELLED), json.dumps(GOOD))
    assert ask(e).kind == S.STOPPED and len(e.prompts) == 1


def test_missing_object_moves_on_to_the_next_engine():
    a, b = Fake("prose", name="a"), Fake(json.dumps(GOOD), name="b")
    r = ask(a, b)
    assert r.ok and r.engine == "b" and len(r.receipts) == 1


def test_the_budget_covers_all_rounds():
    now = [0.0]

    class Slow(Fake):
        def run(self, prompt, **kw):
            now[0] += 80
            return super().run(prompt, **kw)
    e = Slow("prose", json.dumps(GOOD))
    r = ask(e, budget_s=100, clock=lambda: now[0])
    assert r.kind == S.INVALID and len(e.prompts) == 1          # 20 s left: not enough for a round
