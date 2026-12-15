import json

import pytest

from harness.prepush import receipt as R
from harness.prepush.run import parse_refs
from harness.models import chain as C

# History: a -> b -> c -> d (linear)
ORDER = ["a", "b", "c", "d"]


def anc(older, newer):
    return ORDER.index(older) <= ORDER.index(newer)


def rc(sha, code, at, scope=R.FULL, host="h1"):
    return R.Receipt(sha, code, scope, host, at)


def decide(target, receipts, changed=("docs/x.md",)):
    return R.decide(target, receipts, host="h1", is_ancestor=anc,
                    changed_since=lambda b, t: list(changed), cheap_globs=["docs/*", "*.md"])


def test_no_receipt_means_full():
    assert decide("d", []).scope == R.FULL


def test_green_ancestor_and_cheap_diff_means_guard_never_zero():
    d = decide("d", [rc("b", 0, 10)])
    assert d.scope == R.GUARD and d.baseline == "b"
    assert decide("b", [rc("b", 0, 10)]).scope == R.GUARD    # same commit still runs the guard suite


def test_code_change_means_full():
    assert decide("d", [rc("b", 0, 10)], changed=["src/app.py"]).scope == R.FULL


def test_other_host_or_guard_scope_receipts_do_not_count():
    assert decide("d", [rc("b", 0, 10, host="h2")]).scope == R.FULL
    assert decide("d", [rc("b", 0, 10, scope=R.GUARD)]).scope == R.FULL


def test_newer_red_is_not_washed_by_older_green():
    # c went red at t=20; a green on c from t=10 must not clear it
    d = decide("d", [rc("c", 0, 10), rc("c", 1, 20)])
    assert d.scope == R.FULL and "red run" in d.reason


def test_red_is_cleared_by_newer_green_that_contains_it():
    assert decide("d", [rc("b", 1, 10), rc("c", 0, 20)]).scope == R.GUARD


def test_red_from_any_host_vetoes():
    assert decide("d", [rc("b", 0, 10), rc("c", 1, 20, host="h2")]).scope == R.FULL


def test_ledger_tolerates_torn_lines(tmp_path):
    p = str(tmp_path / "r.jsonl")
    R.append(p, rc("a", 0, 1))
    with open(p, "a") as f:
        f.write('{"sha": "b", "rc"\n')
    assert [r.sha for r in R.load(p)] == ["a"]


def test_parse_refs_skips_deletes():
    zero = "0" * 40
    text = "refs/heads/x %s refs/heads/x %s\nrefs/heads/y %s refs/heads/y %s\n" % ("1" * 40, zero, zero, "2" * 40)
    assert parse_refs(text) == ["1" * 40]


# ── runner chain ───────────────────────────────────────────────────────────────────────────────
class Fake:
    def __init__(self, name, outcome):
        self.name, self.outcome, self.calls = name, outcome, 0

    def run(self, prompt, *, cwd, timeout_s):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def test_chain_falls_through_and_cools_down_rate_limited(tmp_path):
    cd = C.Cooldowns(str(tmp_path / "cd.json"))
    a = Fake("local", C.Outcome(C.RATE_LIMITED, retry_after_s=600))
    b = Fake("vendor", C.Outcome(C.OK, text="answer"))
    led = str(tmp_path / "ledger.jsonl")
    r = C.run_chain("q", [a, b], purpose="t", cooldowns=cd, ledger_path=led)
    assert r.ok and r.engine == "vendor" and cd.cooling("local")
    row = json.loads(open(led).read())
    assert "text" not in row and [x["kind"] for x in row["attempts"]] == ["rate_limited", "ok"]
    r2 = C.run_chain("q", [a, b], purpose="t", cooldowns=cd)
    assert a.calls == 1 and r2.attempts[0]["kind"] == "skipped_cooldown"


def test_cancel_stops_the_chain():
    b = Fake("b", C.Outcome(C.OK, text="x"))
    r = C.run_chain("q", [Fake("a", C.Outcome(C.CANCELLED)), b], purpose="t")
    assert r.status == "stopped" and b.calls == 0


def test_invalid_output_and_engine_crash_fall_through_honestly():
    r = C.run_chain("q", [Fake("a", C.Outcome(C.OK, text="  ")), Fake("b", RuntimeError("boom"))],
                    purpose="t")
    assert r.status == "failed" and [x["kind"] for x in r.attempts] == ["invalid_output", "error"]


def test_budget_reserves_time_for_later_legs():
    seen = []

    class Rec(Fake):
        def run(self, prompt, *, cwd, timeout_s):
            seen.append(timeout_s)
            return C.Outcome(C.ERROR)

    C.run_chain("q", [Rec("a", None), Rec("b", None)], purpose="t", budget_s=100, clock=lambda: 0.0)
    assert seen == [70, 100]


@pytest.mark.parametrize("rcode,err,kind", [(0, "", "ok"), (1, "Error: 429 Too Many Requests", "rate_limited"),
                                            (1, "invalid api key", "auth"), (130, "", "cancelled"),
                                            (2, "segfault", "error")])
def test_classify_exit(rcode, err, kind):
    assert C.classify_exit(rcode, "", err) == kind


def test_cheap_globs_use_path_globs_not_fnmatch():
    # fnmatch's "*" crosses "/" (docs/pitfalls/core/fnmatch-star-crosses-directories.md)
    assert R.only_cheap(["docs/a.md"], ["docs/*"])
    assert not R.only_cheap(["docs/sub/a.py"], ["docs/*"])
    assert R.only_cheap(["docs/sub/a.md", "README.md"], ["docs/**", "**/*.md"])
