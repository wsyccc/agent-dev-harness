"""Is this already filed? — so that unattended agents do not fill the tracker with copies.

Several agents (and re-runs of the same one) report the same problem in slightly different words; each
copy is then worked on separately. :func:`file_issue` is the one way in: it looks first, and adds what is
new to the existing issue as a comment instead of opening another.

**Missing a duplicate is cheap, merging two different things is not** — the second one would survive only
as a comment nobody works on. So an issue counts as the same only when

1. it carries the same ``source`` marker (a caller's own stable id for what it reports), or
2. the titles are equal apart from case, spacing and closing punctuation, or
3. one title says everything the other says, in the same order, plus little else.

Rule 3 is refused as soon as the titles *disagree*: each has a word the other lacks ("staging" /
"production", "enable" / "disable"), a number or version appears on one side only, one is negated, or the
common words come in another order ("copy A to B" / "copy B to A"). Similar issues that do not qualify are
returned as ``related`` for the caller to mention.

Only open issues are considered: a problem that comes back after its issue was closed is a new issue.
Words are weighted by how rare they are among the open titles, so "fix" and "error" count for little.
Chinese and Japanese text is compared by pairs of adjacent characters.

Two processes filing at the same moment can still both create one: the tracker seam has no
"create if absent".
"""
from __future__ import annotations

import math
import re
from collections import Counter
from typing import Iterable, List, NamedTuple, Optional, Sequence, Set, Tuple

from ..core.tracker import Issue, IssueTracker

SAME_TITLE = 0.75               # weighted overlap of the titles from which rule 3 applies
RELATED_TITLE = 0.40
MAX_RELATED = 3
CLOSED = frozenset({"closed", "done", "merged", "cancelled", "dropped"})
NEGATIONS = frozenset({"not", "no", "never", "without", "cannot", "don't", "doesn't", "can't", "won't", "isn't", "didn't"})
_CJK = "\u3040-\u30ff\u3400-\u9fff"
# a sign belongs to a number only at the start of a word ("-5", not "utf-8"); + and # end names (c++, c#)
_WORD_RE = re.compile(r"(?<![a-z0-9])[+\-\u2212]\d[\d.]*|[a-z0-9](?:[a-z0-9_.\-']*[a-z0-9])?[+#]*|[%s]+" % _CJK)


class Match(NamedTuple):
    issue: Optional[Issue] = None
    why: str = ""
    related: Tuple[Issue, ...] = ()


class Filed(NamedTuple):
    issue: Issue
    created: bool
    why: str = ""
    related: Tuple[Issue, ...] = ()


def words(title: str) -> List[str]:
    out: List[str] = []
    for w in _WORD_RE.findall((title or "").lower().replace("\u2019", "'")):
        if re.match("[%s]" % _CJK, w) and len(w) > 1:
            out += [w[i:i + 2] for i in range(len(w) - 1)]
        else:
            out.append(w)
    return out


def plain(title: str) -> str:
    return " ".join((title or "").lower().split()).rstrip(".!?\u3002\uff01\uff1f ")


def _special(ws: Iterable[str]) -> Set[str]:
    return {w for w in ws if w in NEGATIONS or any(c.isdigit() for c in w)}


def disagree(a: Sequence[str], b: Sequence[str]) -> bool:
    """Do two titles (as :func:`words`) contradict each other? See the module docstring."""
    sa, sb = set(a), set(b)
    if (sa - sb and sb - sa) or _special(sa) != _special(sb):
        return True
    return [w for w in a if w in sb] != [w for w in b if w in sa]


def overlap(a: Set[str], b: Set[str], seen: Counter, n: int) -> float:
    def weight(ws: Iterable[str]) -> float:
        return sum(math.log((n + 2) / (seen[w] + 1)) + 0.1 for w in ws)
    return weight(a & b) / weight(a | b) if a and b else 0.0


def source_line(source: str) -> str:
    return "source: " + " ".join(source.split())


def has_source(issue: Issue, source: str) -> bool:
    """A whole line, so ``check-1`` is not found in ``check-12``."""
    line = source_line(source)
    return any(line == x.strip() for text in (issue.body, *issue.comments) for x in (text or "").split("\n"))


def find(issues: Iterable[Issue], title: str, *, source: str = "", closed: Iterable[str] = CLOSED) -> Match:
    """Pure. The open issue that is about the same thing, if any."""
    shut = set(closed)
    act = [i for i in issues if i.status not in shut]
    if source.strip():
        for i in act:
            if has_source(i, source):
                return Match(i, "same source")
    for i in act:
        if plain(title) and plain(title) == plain(i.title):
            return Match(i, "same title")
    mine, theirs = words(title), [(i, words(i.title)) for i in act]
    seen = Counter(w for _, ws in theirs for w in set(ws))
    scored = sorted(((overlap(set(mine), set(ws), seen, len(act)), i, ws) for i, ws in theirs),
                    key=lambda x: -x[0])
    same = next((i for s, i, ws in scored if s >= SAME_TITLE and not disagree(mine, ws)), None)
    related = tuple(i for s, i, _ in scored if s >= RELATED_TITLE and i is not same)[:MAX_RELATED]
    return Match(same, "nearly the same title" if same else "", related)


def file_issue(tracker: IssueTracker, title: str, body: str = "", *, kind: str = "feature", source: str = "",
               closed: Iterable[str] = CLOSED) -> Filed:
    """Create the issue, or add this report to the open one that is already about it. Filing the same
    report again changes nothing."""
    text = "\n\n".join(x for x in (body.strip(), source_line(source) if source.strip() else "") if x)
    m = find(tracker.list(), title, source=source, closed=closed)
    if m.issue is None:
        return Filed(tracker.create(title, text, kind), True, "", m.related)
    note = "\n\n".join(x for x in ("Reported again: " + title, text) if x)
    known = plain(title) == plain(m.issue.title) and text == (m.issue.body or "").strip()
    if not known and note not in m.issue.comments:
        tracker.comment(m.issue.number, note)
    return Filed(m.issue, False, m.why, m.related)
