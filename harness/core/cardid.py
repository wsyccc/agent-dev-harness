"""Card ids and task-branch names — the *single* parser for both (pure, zero dependencies).

A "card" is a unit of work handed to an agent. It has exactly two shapes:

* root card  = ``<issue-number>``        e.g. ``1234``    (always backed by a real tracker issue)
* child card = ``<issue-number>-<n>``    e.g. ``1234-2``  (n >= 1, no leading zero)

Child cards are slices split out of a large root card after its implementation doc is written.
They have no tracker issue of their own, so every consumer that talks to the tracker must use the
**root** number — :func:`root_issue` and :func:`tracker_status_target` exist so nobody re-derives it.

Task branches are ``<kind>/<card-id>`` where kind is ``bug``, ``feature`` or ``hotfix``.

Why a module for a regex? Because the regex had been copy-pasted into ~6 consumers (branch guard,
"second PR" gate, PR-body linker, pod launcher, findings keys, status write-back) and the copies
had started to drift. One parser, one test file, every consumer imports it.

Invariants (locked by ``tests/test_cardid.py``):

* a plain number parses to ``card_id == root == input`` and ``sub is None``;
* ``-0``, leading-zero sub numbers, multiple ``-`` segments or any other character are *not* card ids
  (strict: rather fail to recognise than mistake an odd string for a child card).
"""
from __future__ import annotations

import re
from typing import NamedTuple, Optional

ROOT_PATTERN = r"[0-9]+"
SUB_PATTERN = r"[1-9][0-9]*"
#: Unanchored fragment for consumers that build their own regex. Must be followed by an anchor
#: or a fixed separator, otherwise backtracking can eat the ``-<n>`` half.
CARD_ID_PATTERN = r"%s(?:-%s)?" % (ROOT_PATTERN, SUB_PATTERN)

_CARD_RE = re.compile(r"(?P<root>%s)(?:-(?P<sub>%s))?" % (ROOT_PATTERN, SUB_PATTERN))

BRANCH_KINDS = ("bug", "feature", "hotfix")
TASK_BRANCH_RE = re.compile(r"^(?P<kind>%s)/(?P<card>%s)$" % ("|".join(BRANCH_KINDS), CARD_ID_PATTERN))


class CardId(NamedTuple):
    card_id: str
    root: str
    sub: Optional[int]

    @property
    def is_sub(self) -> bool:
        return self.sub is not None


def parse(raw: object, *, exact: bool = False) -> Optional[CardId]:
    """``"1234"`` / ``"1234-2"`` -> :class:`CardId`; anything else -> ``None``.

    ``exact=True`` disables whitespace stripping. Entry gates (the pod launcher, the dispatcher)
    use it: a value like ``"123 "`` would otherwise flow verbatim into log paths and prompts.
    """
    if raw is None or isinstance(raw, bool):
        return None
    s = str(raw) if exact else str(raw).strip()
    m = _CARD_RE.fullmatch(s)
    if not m:
        return None
    sub = m.group("sub")
    return CardId(s, m.group("root"), int(sub) if sub else None)


def is_card_id(raw: object, *, exact: bool = False) -> bool:
    return parse(raw, exact=exact) is not None


def root_issue(raw: object) -> Optional[str]:
    c = parse(raw)
    return c.root if c else None


def make(root: object, sub: Optional[int] = None) -> str:
    """Build a card id. Invalid input raises ``ValueError`` — never guess."""
    r = str(root if root is not None else "").strip()
    if not re.fullmatch(ROOT_PATTERN, r):
        raise ValueError("root issue number must be digits: %r" % (root,))
    if sub is None:
        return r
    if isinstance(sub, bool) or not isinstance(sub, int) or sub < 1:
        raise ValueError("child index must be an int >= 1: %r" % (sub,))
    return "%s-%d" % (r, sub)


def title_names_card(title: object, task_id: object) -> Optional[CardId]:
    """Does a report title (first word, optional leading ``#``) refer to *this* pod's card?

    A child-card pod also accepts its root number (child cards report under the root issue).
    Anything else -> ``None``: never let another card's report masquerade as ours.
    """
    head = str(title or "").split()
    t = parse(head[0].lstrip("#")) if head else None
    m = parse(task_id)
    if t is None or m is None:
        return None
    if t.card_id == m.card_id or (m.is_sub and not t.is_sub and t.root == m.root):
        return m
    return None


def tracker_status_target(raw: object) -> Optional[str]:
    """Which issue should get a status write-back (``Pending Merge`` / ``Done``) for this card?

    * root card  -> itself;
    * child card -> ``None``: a child merges into the *parent branch*, not mainline, so marking the
      root issue done would be a lie. The parent card writes back once, at the very end;
    * not a card id -> returned verbatim (let the tracker client report the bad value loudly).
    """
    s = str(raw if raw is not None else "").strip()
    if not s:
        return None
    c = parse(s)
    if c is None:
        return s
    return None if c.is_sub else c.root


# ── task branches ────────────────────────────────────────────────────────────────────────────

class TaskBranch(NamedTuple):
    kind: str
    card: CardId


def parse_task_branch(branch: object) -> Optional[TaskBranch]:
    m = TASK_BRANCH_RE.fullmatch(str(branch or "").strip())
    if not m:
        return None
    card = parse(m.group("card"))
    assert card is not None  # the regex already guarantees the shape
    return TaskBranch(m.group("kind"), card)


def task_branch(kind: str, card_id: object) -> str:
    if kind not in BRANCH_KINDS:
        raise ValueError("branch kind must be one of %s: %r" % (BRANCH_KINDS, kind))
    c = parse(card_id, exact=True)
    if c is None:
        raise ValueError("not a card id: %r" % (card_id,))
    return "%s/%s" % (kind, c.card_id)
