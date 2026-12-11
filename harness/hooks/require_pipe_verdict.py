#!/usr/bin/env python3
"""PreToolUse(Bash): block pipelines that would swallow a verdict-bearing exit code.

Verdict: :mod:`harness.gates.pipeverdict` (fails open on anything it cannot lex).
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

from harness.gates import pipeverdict  # noqa: E402
from harness.hooks import _payload  # noqa: E402

NAME = "require-pipe-verdict"


def main() -> None:
    cmd = _payload.read_bash_command()
    if not cmd:
        _payload.allow(NAME)
    found = pipeverdict.swallowed_rc(cmd)
    if found:
        _payload.deny(NAME, "This pipeline hides the exit code you need:\n" + pipeverdict.describe(found))
    _payload.allow(NAME)


if __name__ == "__main__":
    main()
