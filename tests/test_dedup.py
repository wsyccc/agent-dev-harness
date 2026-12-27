"""knowledge.dedup: what is the same issue, what only looks like it, and filing twice."""
import pytest

from harness.core.tracker import Issue
from harness.knowledge import dedup as D
from harness.plugins.tracker.local_json import LocalJsonTracker

LONG = "Nightly backup job fails with a permission error on staging"
OTHERS = [Issue("90", "Add dark mode to the settings page"), Issue("91", "Login page is slow after an update"),
          Issue("92", "Error while exporting a report to CSV")]


def same(a, b):
    return D.find([Issue("1", b), *OTHERS], a).issue is not None


@pytest.mark.parametrize("a,b", [
    (LONG, LONG),
    (LONG.upper() + " .", LONG),
    ("The " + LONG, LONG),                                       # one word more
    ("备份任务每天半夜都会失败", "备份任务每天半夜都会失败。"),
])
def test_same(a, b):
    assert same(a, b) and same(b, a)


@pytest.mark.guard
@pytest.mark.parametrize("a,b", [
    (LONG, LONG.replace("staging", "production")),
    ("Enable automatic retry of failed nightly backup jobs", "Disable automatic retry of failed nightly backup jobs"),
    ("Upgrade the database server to version 16.2", "Upgrade the database server to version 16.3"),
    ("Upgrade the database server to version", "Upgrade the database server to version 16"),
    ("Copy the records from archive to primary", "Copy the records from primary to archive"),
    ("The cache is invalidated after a deploy finishes", "The cache is not invalidated after a deploy finishes"),
    ("Set the default offset to -5 for new charts", "Set the default offset to 5 for new charts"),
    ("Crash in the C parser", "Crash in the C++ parser"),
    ("把记录从归档库复制到主库", "把记录从主库复制到归档库"),
    ("", ""),
])
def test_not_the_same(a, b):
    assert not same(a, b) and not same(b, a)


@pytest.mark.guard
def test_closed_issues_are_not_reused():
    assert D.find([Issue("1", LONG, status="done")], LONG).issue is None
    assert D.find([Issue("1", LONG, status="parked")], LONG, closed=["parked"]).issue is None


@pytest.mark.guard
def test_source_is_matched_as_a_whole():
    old = Issue("1", "Something", body="text\n\nsource: check-12")
    assert D.find([old], "Other words", source="check-12").why == "same source"
    assert D.find([old], "Other words", source="check-1").issue is None
    assert D.find([Issue("2", "S", comments=["x\nsource: check-1"])], "Other", source="check-1").issue.number == "2"


def test_similar_ones_are_only_mentioned():
    m = D.find([Issue("1", LONG), *OTHERS], LONG.replace("staging", "production"))
    assert m.issue is None and [i.number for i in m.related] == ["1"]


def test_filing_twice(tmp_path):
    t = LocalJsonTracker(str(tmp_path / "t.json"))
    first = D.file_issue(t, LONG, "log A", kind="bug", source="check-1")
    assert first.created and first.issue.kind == "bug"
    assert not D.file_issue(t, LONG, "log A", kind="bug", source="check-1").created
    assert t.get("1").comments == []                             # the very same report adds nothing
    for _ in range(2):
        again = D.file_issue(t, "Backups broken", "log B", source="check-1")
        assert (again.created, again.issue.number, again.why) == (False, "1", "same source")
    assert t.get("1").comments == ["Reported again: Backups broken\n\nlog B\n\nsource: check-1"]
    t.set_status("1", "done")
    assert D.file_issue(t, LONG, "log C", source="check-1").created and len(t.list()) == 2
