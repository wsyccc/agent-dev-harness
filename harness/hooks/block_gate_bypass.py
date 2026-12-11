#!/usr/bin/env python3
"""PreToolUse(Bash): never let an agent push/commit with a git hook disabled.

Verdict: :mod:`harness.gates.gatebypass`. Infrastructure problems fail open with a trace line;
a positive verdict always blocks.
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

from harness.gates import gatebypass, shellsplit  # noqa: E402
from harness.hooks import _payload  # noqa: E402

NAME = "block-gate-bypass"


def main() -> None:
    cmd = _payload.read_bash_command()
    if not cmd:
        _payload.allow(NAME)
    try:
        found = gatebypass.hits(cmd)
    except shellsplit.LexError as e:
        _payload.allow(NAME, "cannot lex command (%s); allowing" % e)
    except Exception as e:  # noqa: BLE001
        _payload.allow(NAME, "internal error (%s: %s); allowing" % (type(e).__name__, e))
    if found:
        _payload.deny(NAME, gatebypass.describe(found))
    _payload.allow(NAME)


if __name__ == "__main__":
    main()
