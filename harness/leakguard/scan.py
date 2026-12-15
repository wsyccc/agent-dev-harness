"""The scanner: text in, findings out (pure; no git, no files except :func:`load_allow`).

A finding names *where* (a file path, ``commit <sha> message``, ``ref name`` …), the line, the rule
(built-in rule name, or ``denylist <file>:<line>``) and a **masked** excerpt: the first three
characters and the length. Findings are printed to terminals and CI logs; printing the secret or
the private term in full would leak it a second time — so the *location* is redacted the same way
(a file named after a private term must not be printed either).

Text containing NUL bytes (binary files, UTF-16) is scanned twice: as is, and with the NULs
removed, so ASCII-range content of a UTF-16 file is still judged. Binary content is never skipped.

The allowlist is a set of **literal** values (exact match of the flagged text) — not regexes, so a
single ``"."`` cannot switch every rule off. It applies to built-in shapes only.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import FrozenSet, Iterable, List, Optional, Sequence, Tuple

from . import rules as RL
from .denylist import Term

ALLOW_FILE = ".harness/leakscan.json"     # git path (always "/")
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
                 allow: Iterable[str] = ()):
        self.builtin = builtin
        self.rules = RL.RULES if builtin else ()
        self.terms = tuple(terms)
        self.allow: FrozenSet[str] = frozenset(allow)

    def with_allow(self, allow: Iterable[str]) -> "Scanner":
        return Scanner(self.terms, builtin=self.builtin, allow=allow)

    def _matches(self, text: str, exempt: FrozenSet[str] = frozenset()):
        for r in self.rules:
            for m in r.matches(text):
                if m.group(0) not in self.allow and m.group(0) not in exempt:
                    yield r.name, r.category, m
        for t in self.terms:                 # a private term is never exempt, not even in an own identity
            for m in t.regex.finditer(text):
                if m.group(0):
                    yield "denylist " + t.label, "private", m

    def scan_line(self, text: str, *, exempt: FrozenSet[str] = frozenset()) -> List[Tuple[str, str, str]]:
        """-> ``[(rule, category, matched_text)]`` for one line. ``exempt``: exact values to ignore
        (the pushing user's own configured identity)."""
        out = [(rule, cat, m.group(0)) for rule, cat, m in self._matches(text, exempt)]
        if "\0" in text:
            seen = {(r, v) for r, _, v in out}
            out += [x for x in self.scan_line(text.replace("\0", ""), exempt=exempt) if (x[0], x[2]) not in seen]
        return out

    def redact(self, text: str) -> str:
        """``text`` with every match replaced by its mask (for printing locations)."""
        merged: List[List[int]] = []
        for a, b in sorted({m.span() for _, _, m in self._matches(text)}):
            if merged and a < merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], b)     # overlapping matches mask as one span
            else:
                merged.append([a, b])
        out, pos = [], 0
        for a, b in merged:
            out.append(text[pos:a])
            out.append("<%s>" % mask(text[a:b]))
            pos = b
        out.append(text[pos:])
        return "".join(out)

    def scan_text(self, text: str, where: str, *, first_line: int = 1,
                  exempt: FrozenSet[str] = frozenset()) -> List[Finding]:
        out: List[Finding] = []
        safe_where = self.redact(where)
        for i, line in enumerate((text or "").splitlines()):
            for rule, cat, val in self.scan_line(line, exempt=exempt):
                out.append(Finding(safe_where, first_line + i, rule, cat, mask(val)))
        return out

    def scan_lines(self, lines: Iterable[Tuple[int, str]], where: str) -> List[Finding]:
        out: List[Finding] = []
        safe_where = self.redact(where)
        for n, line in lines:
            for rule, cat, val in self.scan_line(line):
                out.append(Finding(safe_where, n, rule, cat, mask(val)))
        return out

    def count(self, text: str) -> dict:
        """Hit counts per rule over a whole text (for the split classifier)."""
        counts: dict = {}
        for line in (text or "").splitlines():
            for rule, _, _ in self.scan_line(line):
                counts[rule] = counts.get(rule, 0) + 1
        return counts


def parse_allow(text: Optional[str]) -> FrozenSet[str]:
    """``{"allow": ["literal value", …]}`` -> the set of exempt values. ``ValueError`` on a bad file."""
    try:
        data = json.loads(text or "{}")
    except ValueError as e:
        raise ValueError("%s is not valid JSON: %s" % (ALLOW_FILE, e)) from None
    vals = data.get("allow", []) if isinstance(data, dict) else None
    if not isinstance(vals, list) or not all(isinstance(v, str) and v for v in vals):
        raise ValueError("%s must be an object with an 'allow' list of non-empty literal strings" % ALLOW_FILE)
    return frozenset(vals)


def load_allow_file(repo: str) -> FrozenSet[str]:
    """Working-tree allowlist — only for scanning plain files (``leak-scan --file``); hooks read the
    version in the commit / index being judged (:mod:`.gitscan`)."""
    try:
        with open(os.path.join(repo, ALLOW_FILE), encoding="utf-8") as f:
            return parse_allow(f.read())
    except FileNotFoundError:
        return frozenset()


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
