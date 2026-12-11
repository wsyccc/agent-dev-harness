"""Shared IO for PreToolUse hooks: bounded stdin read, allow / deny helpers.

Contract (Claude Code PreToolUse): stdin is JSON ``{tool_name, cwd, tool_input: {command}}``;
exit 0 = allow; exit 2 = deny, stderr is shown to the agent as the reason.
"""
from __future__ import annotations

import json
import sys
from typing import Optional

MAX_STDIN = 1_000_000  # bounded: a caller that never closes stdin must not hang the agent


def read_bash_command(stream=None) -> Optional[str]:
    """The Bash command being run, or ``None`` when this is not a Bash call / payload unreadable."""
    try:
        raw = (stream or sys.stdin).read(MAX_STDIN)
        payload = json.loads(raw or "{}")
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return None
    cmd = (payload.get("tool_input") or {}).get("command")
    return cmd if isinstance(cmd, str) else None


def allow(name: str, trace: str = "") -> "NoReturn":  # type: ignore[name-defined]
    if trace:
        sys.stderr.write("[%s] %s\n" % (name, trace))
    sys.exit(0)


def deny(name: str, message: str) -> "NoReturn":  # type: ignore[name-defined]
    sys.stderr.write("[%s] BLOCKED\n%s\n" % (name, message))
    sys.exit(2)
