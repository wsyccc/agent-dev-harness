import pytest

from harness.core import cardid

pytestmark = pytest.mark.guard


@pytest.mark.parametrize("raw,root,sub", [("1234", "1234", None), ("1234-2", "1234", 2), (" 77 ", "77", None),
                                          ("5-10", "5", 10)])
def test_parse_valid(raw, root, sub):
    c = cardid.parse(raw)
    assert c is not None and c.root == root and c.sub == sub


@pytest.mark.parametrize("raw", ["", "abc", "12-0", "12-01", "12-1-2", "-1", "12-", None, True, "12 3"])
def test_parse_rejects(raw):
    assert cardid.parse(raw) is None


def test_exact_mode_rejects_whitespace():
    assert cardid.parse("123 ", exact=True) is None
    assert cardid.parse("123 ") is not None


def test_plain_number_is_identity():
    c = cardid.parse("994")
    assert c.card_id == c.root == "994" and not c.is_sub


def test_make():
    assert cardid.make("12") == "12"
    assert cardid.make("12", 3) == "12-3"
    for bad in [("x", None), ("12", 0), ("12", True), ("12", "2")]:
        with pytest.raises(ValueError):
            cardid.make(*bad)


def test_status_target_skips_child_cards():
    assert cardid.tracker_status_target("12") == "12"
    assert cardid.tracker_status_target("12-2") is None
    assert cardid.tracker_status_target("garbage") == "garbage"
    assert cardid.tracker_status_target("") is None


def test_title_names_card():
    assert cardid.title_names_card("#12 fix login", "12").card_id == "12"
    assert cardid.title_names_card("12 parent report", "12-2").card_id == "12-2"  # child accepts its root
    assert cardid.title_names_card("12-3 other child", "12-2") is None
    assert cardid.title_names_card("12-2 child", "12") is None


def test_task_branch_roundtrip():
    assert cardid.task_branch("bug", "12-2") == "bug/12-2"
    b = cardid.parse_task_branch("hotfix/99")
    assert b.kind == "hotfix" and b.card.root == "99"
    for bad in ["main", "feature/abc", "bugs/12", "bug/12-0", "bug/12/x"]:
        assert cardid.parse_task_branch(bad) is None
    with pytest.raises(ValueError):
        cardid.task_branch("chore", "12")
