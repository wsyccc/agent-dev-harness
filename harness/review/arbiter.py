"""Arbiter C — called only when B and the approved design genuinely disagree on a review finding.

C sees A's position (the approved design.md — A is stateless, so its position *is* the document),
B's position, and the disputed point; it may gather its own evidence. C only produces a binding
verdict; applying it (code change, design.md edit, reply + resolve) is a separate B turn.
"""
from __future__ import annotations

from typing import Any, Dict

from ..dispatch.agents import ROLE_C, AgentRunner


def build_prompt(*, feature: str, dispute: str, a_view: str, b_view: str) -> str:
    return (
        "You are arbiter C for feature `%s`. A reviewer finding is disputed and you make the final, "
        "binding call.\n\nDISPUTED POINT:\n%s\n\nDESIGN POSITION (approved design.md):\n%s\n\n"
        "IMPLEMENTER POSITION (B):\n%s\n\n"
        "Gather whatever evidence you need (read the code, run read-only commands). Prefer the approved "
        "design unless it causes a real correctness problem. End with exactly one fenced json block:\n"
        '{"verdict": "<what must be done>", "rationale": "<why>", "evidence": ["<fact>", ...]}'
        % (feature, dispute, a_view, b_view))


def arbitrate(runner: AgentRunner, *, feature: str, dispute: str, a_view: str, b_view: str,
              repo_dir: str) -> Dict[str, Any]:
    res = runner.spawn(build_prompt(feature=feature, dispute=dispute, a_view=a_view, b_view=b_view),
                       cwd=repo_dir, role=ROLE_C, task="arbitrate/%s" % feature)
    p = res.payload or {}
    return {"ok": res.ok, "verdict": p.get("verdict"), "rationale": p.get("rationale"),
            "evidence": p.get("evidence") or [], "rate_limited": res.rate_limited}
