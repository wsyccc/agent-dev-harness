#!/usr/bin/env python3
"""Stop hook: a headless session may not end its turn while its background tasks are running.

Verdict: :mod:`harness.gates.stopgate`. Block = one JSON line ``{"decision": "block", "reason": …}``
on stdout and exit 0 (Claude Code's Stop-hook contract). Unreadable payload or any internal error
-> allow with a trace line on stderr.
"""
from __future__ import annotations

import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__)))))

NAME = "require-foreground-wait"
MAX_STDIN = 1_000_000


def main() -> int:
    try:
        from harness.core import config as C  # noqa: PLC0415
        from harness.gates import stopgate  # noqa: PLC0415
        payload = json.loads(sys.stdin.read(MAX_STDIN) or "{}")
        d = stopgate.decide(entrypoint=C.load().str("CLAUDE_CODE_ENTRYPOINT"), payload=payload)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[%s] cannot judge (%s: %s); allowing\n" % (NAME, type(e).__name__, e))
        return 0
    if d.action == stopgate.BLOCK:
        sys.stdout.write(json.dumps({"decision": "block", "reason": "[%s] %s" % (NAME, d.message)}) + "\n")
    elif d.message:
        sys.stderr.write("[%s] %s\n" % (NAME, d.message))
    return 0


if __name__ == "__main__":
    sys.exit(main())
