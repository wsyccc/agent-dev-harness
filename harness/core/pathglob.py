"""Path globs that respect ``/`` (pure). Used wherever a rule table maps paths to something.

``*`` and ``?`` never cross a ``/``; ``**`` as a whole segment matches zero or more segments
(``a/**/b`` matches ``a/b`` and ``a/x/y/b``; a trailing ``a/**`` matches everything under ``a/``).
``fnmatch`` is not used because its ``*`` crosses directories, which makes "first matching rule
wins" tables silently swallow files they were never meant to cover.
"""
from __future__ import annotations

import re
from functools import lru_cache
from typing import Pattern


@lru_cache(maxsize=4096)
def compile_glob(pattern: str) -> Pattern[str]:
    segs = pattern.strip("/").split("/")
    out = []
    for i, seg in enumerate(segs):
        last = i == len(segs) - 1
        if seg == "**":
            out.append(".*" if last else "(?:[^/]+/)*")
            continue
        body = []
        for ch in seg:
            body.append("[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch))
        out.append("".join(body) + ("" if last else "/"))
    return re.compile("".join(out) + r"\Z")


def match(path: str, pattern: str) -> bool:
    return compile_glob(pattern).match(path.strip("/")) is not None
