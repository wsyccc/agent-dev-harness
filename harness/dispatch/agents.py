"""Agent seam: how the pipeline starts an agent turn, and the result shape it gets back.

Agents end every turn with exactly one fenced ``json`` block (the *contract*); :func:`last_json_block`
extracts it. Everything else the agent printed is for humans.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Protocol

from ..core import config as C

ROLE_A, ROLE_B, ROLE_C = "A", "B", "C"

_FENCE = re.compile(r"```json\s*\n(.*?)\n```", re.S)


@dataclass
class AgentResult:
    ok: bool
    payload: Dict[str, Any] = field(default_factory=dict)
    session_id: Optional[str] = None
    rate_limited: bool = False
    wait_until: Optional[str] = None
    error: str = ""


class AgentRunner(Protocol):
    def spawn(self, prompt: str, *, cwd: str, role: str, task: str,
              session_id: Optional[str] = None) -> AgentResult: ...


def last_json_block(text: str) -> Dict[str, Any]:
    """The last fenced json object in ``text``; ``{}`` if there is none or it does not parse."""
    for raw in reversed(_FENCE.findall(text or "")):
        try:
            v = json.loads(raw)
        except ValueError:
            continue
        if isinstance(v, dict):
            return v
    return {}


class ClaudeCodeRunner:
    """Runs a headless Claude Code turn: ``claude -p <prompt> --output-format json [--resume <sid>]``.

    Unset arguments come from the config (``HARNESS_CLAUDE_BIN``, ``HARNESS_AGENT_TIMEOUT_S``)."""

    def __init__(self, binary: Optional[str] = None, extra_args: tuple = (), timeout_s: Optional[int] = None):
        cfg = C.load() if binary is None or timeout_s is None else None
        self.binary = binary if binary is not None else cfg.str("HARNESS_CLAUDE_BIN")
        self.timeout_s = timeout_s if timeout_s is not None else cfg.int("HARNESS_AGENT_TIMEOUT_S")
        self.extra_args = tuple(extra_args)

    def spawn(self, prompt: str, *, cwd: str, role: str, task: str,
              session_id: Optional[str] = None) -> AgentResult:
        argv = [self.binary, "-p", prompt, "--output-format", "json", *self.extra_args]
        if session_id:
            argv += ["--resume", session_id]
        try:
            p = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=self.timeout_s)
        except subprocess.TimeoutExpired:
            return AgentResult(False, error="timeout after %ss" % self.timeout_s)
        except FileNotFoundError:
            return AgentResult(False, error="%s not installed" % self.binary)
        try:
            env = json.loads(p.stdout or "{}")
        except ValueError:
            env = {}
        text = str(env.get("result") or "")
        limited = bool(re.search(r"usage limit|rate limit", text + (p.stderr or ""), re.I))
        return AgentResult(ok=p.returncode == 0 and not env.get("is_error") and not limited,
                           payload=last_json_block(text), session_id=env.get("session_id"),
                           rate_limited=limited, error=(p.stderr or "")[-300:])
