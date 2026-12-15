"""The scanner: text in, findings out (pure; no git, no files except :func:`load_allow`).

A finding names *where* (a file path, ``commit <sha> message``, ``ref name`` …), the line, the rule
(built-in rule name, or ``denylist <file>:<line>``) and a **masked** excerpt: the first three
characters and the length. Findings are printed to terminals and CI logs; printing the secret or
the private term in full would leak it a second time.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import Iterable, List, Optional, Pattern, Sequence, Tuple

from . import rules as RL
from .denylist import Term

ALLOW_FILE = os.path.join(".harness", "leakscan.json")
MAX_LINE = 4000          # longer lines are scanned in full but excerpted from the match only
MAX_RENDER = 40


@dataclass(frozen=True)
class Finding:
    where: str
    line: int
    rule: str
    category: str
    excerpt: str


def mask(s: str) -> str:
    s = s.strip()
    return "%s… (%d chars)" % (s[:3], len(s)) if len(s) > 3 else "… (%d chars)" % len(s)


class Scanner:
    def __init__(self, terms: Sequence[Term] = (), *, builtin: bool = True,
                 allow: Sequence[Pattern[str]] = ()):
        self.rules = RL.RULES if builtin else ()
        self.terms = tuple(terms)
        self.allow = tuple(allow)

    def _allowed(self, value: str) -> bool:
        return any(a.search(value) for a in self.allow)

    def scan_line(self, text: str) -> List[Tuple[str, str, str]]:
        """-> ``[(rule, category, matched_text)]`` for one line."""
        out: List[Tuple[str, str, str]] = []
        for r in self.rules:
            for m in r.matches(text):
                if not self._allowed(m.group(0)):
                    out.append((r.name, r.category, m.group(0)))
        for t in self.terms:
            for m in t.regex.finditer(text):
                if m.group(0):
                    out.append(("denylist " + t.label, "private", m.group(0)))
        return out

    def scan_text(self, text: str, where: str, *, first_line: int = 1) -> List[Finding]:
        out: List[Finding] = []
        for i, line in enumerate((text or "").splitlines()):
            for rule, cat, val in self.scan_line(line):
                out.append(Finding(where, first_line + i, rule, cat, mask(val)))
        return out

    def scan_lines(self, lines: Iterable[Tuple[int, str]], where: str) -> List[Finding]:
        out: List[Finding] = []
        for n, line in lines:
            for rule, cat, val in self.scan_line(line):
                out.append(Finding(where, n, rule, cat, mask(val)))
        return out

    def count(self, text: str) -> dict:
        """Hit counts per rule over a whole text (for the split classifier)."""
        counts: dict = {}
        for line in (text or "").splitlines():
            for rule, _, _ in self.scan_line(line):
                counts[rule] = counts.get(rule, 0) + 1
        return counts


def parse_allow(text: str) -> List[Pattern[str]]:
    """``{"allow": ["regex", …]}`` -> compiled patterns. Raises ``ValueError`` on a bad file."""
    data = json.loads(text or "{}")
    if not isinstance(data, dict) or not isinstance(data.get("allow", []), list):
        raise ValueError("%s must be an object with an 'allow' list of regexes" % ALLOW_FILE)
    try:
        return [re.compile(str(x)) for x in data.get("allow", [])]
    except re.error as e:
        raise ValueError("%s: invalid regex: %s" % (ALLOW_FILE, e)) from None


def load_allow(repo: str) -> List[Pattern[str]]:
    try:
        with open(os.path.join(repo, ALLOW_FILE), encoding="utf-8") as f:
            return parse_allow(f.read())
    except FileNotFoundError:
        return []


def dedupe(findings: Iterable[Finding]) -> List[Finding]:
    seen, out = set(), []
    for f in findings:
        k = (f.where.split(" @ ")[0], f.rule, f.excerpt)
        if k in seen:
            continue
        seen.add(k)
        out.append(f)
    return out


def render(findings: Sequence[Finding], *, header: Optional[str] = None) -> str:
    lines = [header or "leak scan: %d finding(s) -> blocked" % len(findings)]
    for f in findings[:MAX_RENDER]:
        loc = "%s:%d" % (f.where, f.line) if f.line else f.where
        lines.append("  %-48s %-26s %s" % (loc, f.rule, f.excerpt))
    if len(findings) > MAX_RENDER:
        lines.append("  … and %d more" % (len(findings) - MAX_RENDER))
    lines.append("Fix: remove or rewrite the content (and the commit that added it — amend or rebase before "
                 "pushing; a pushed public commit cannot be taken back). A built-in shape that is really a public "
                 "value may be allowlisted in .harness/leakscan.json; a denylist term never is. Never skip the hook.")
    return "\n".join(lines)
