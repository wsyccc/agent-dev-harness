"""The private denylist: terms that must never appear in the public repo.

The real list lives outside the repo (``HARNESS_LEAK_DENYLIST``, default
``$HARNESS_PRIVATE_DIR/leak-denylist.txt``); the repo ships only an empty template
(``examples/private/leak-denylist.txt``). Format, one entry per line::

    # comment                     ignored, as are blank lines
    acme                          plain term: case-insensitive, whole word (see below)
    cs:Swift                      case-sensitive whole word (for names that are also common words)
    re:\\bacme[-_ ]?pay\\b         Python regex, case-insensitive (use (?-i:...) for case-sensitive parts)

"Whole word" means: not glued to another *letter or digit*. ``_``, ``-``, ``/`` and ``.`` are
boundaries, so ``acme`` matches ``acme_api``, ``acme-web`` and ``acme.example`` but not
``acmesoft``. Terms containing non-ASCII characters are matched as plain substrings (word
boundaries mean nothing between CJK characters).

Failure direction: a configured path that does not exist raises :class:`DenylistMissing`, and an
invalid regex raises :class:`DenylistError` — both block the commit / push. "Cannot judge" is
never "clean". An *empty* file is accepted: it is how a contributor without private terms says so.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Iterable, List, Pattern, Tuple

from ..core import config as C

DEFAULT_NAME = "leak-denylist.txt"
_EDGE_L, _EDGE_R = r"(?<![A-Za-z0-9])", r"(?![A-Za-z0-9])"


class DenylistError(ValueError):
    pass


class DenylistMissing(DenylistError):
    pass


@dataclass(frozen=True)
class Term:
    label: str          # "<file name>:<line>" — the term itself is never printed
    regex: Pattern[str]


def compile_entry(entry: str) -> Pattern[str]:
    """One denylist line (already stripped, not a comment) -> regex. Raises :class:`DenylistError`."""
    try:
        if entry.startswith("re:"):
            body = entry[3:]
            if not body:
                raise DenylistError("empty regex")
            return re.compile(body, re.I)
        cs = entry.startswith("cs:")
        term = entry[3:] if cs else entry
        if not term.strip():
            raise DenylistError("empty term")
        flags = 0 if cs else re.I
        if term.isascii():
            return re.compile(_EDGE_L + re.escape(term) + _EDGE_R, flags)
        return re.compile(re.escape(term), flags)
    except re.error as e:
        raise DenylistError("invalid regex %r: %s" % (entry, e)) from None


def parse(text: str, *, source: str = "denylist") -> List[Term]:
    """Pure: the text of a denylist file -> terms (labels ``<source>:<line>``)."""
    out: List[Term] = []
    for n, raw in enumerate((text or "").splitlines(), 1):
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        try:
            out.append(Term("%s:%d" % (source, n), compile_entry(s)))
        except DenylistError as e:
            raise DenylistError("%s line %d: %s" % (source, n, e)) from None
    return out


def configured_paths(cfg: C.Config) -> Tuple[str, ...]:
    paths = cfg.paths("HARNESS_LEAK_DENYLIST")
    return tuple(paths) if paths else (C.private_path(cfg, DEFAULT_NAME),)


def load(paths: Iterable[str]) -> List[Term]:
    terms: List[Term] = []
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                text = f.read()
        except FileNotFoundError:
            raise DenylistMissing(
                "leak denylist %s does not exist. Create it from examples/private/leak-denylist.txt "
                "(keep it OUTSIDE this repo) or point HARNESS_LEAK_DENYLIST at the real one. "
                "An empty file means 'no private terms'." % p) from None
        terms.extend(parse(text, source=os.path.basename(p)))
    return terms


def load_configured(cfg: C.Config) -> List[Term]:
    return load(configured_paths(cfg))
