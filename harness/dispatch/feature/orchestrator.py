"""The feature state machine — a pure decision layer.

``decide(st)`` returns *what to do next* and has no side effects (no agent spawn, no git, no file
writes). The executor only *does*; it never decides whether to. That split is what makes the
state transitions unit-testable and reproducible.

Actions: ``await_human`` · ``review_tick(kind=design|impl)`` · ``spawn_plan`` · ``spawn_impl`` ·
``advance_task`` · ``feature_done`` · ``finalize`` · ``halt``.
"""
from __future__ import annotations

from typing import Any, Dict

from . import schema, state


def decide(st: Dict[str, Any]) -> Dict[str, Any]:
    status = st.get("status")
    if status == schema.FS_DISCUSSING:
        return {"action": "await_human", "reason": "discussing"}
    if status == schema.FS_DESIGN_REVIEW:
        return {"action": "review_tick", "kind": "design"}
    if status == schema.FS_TASK_IMPL:
        return _decide_task(st)
    if status == schema.FS_FEATURE_DONE:
        return {"action": "finalize"}
    if status == schema.FS_NEEDS_HUMAN:
        return {"action": "halt", "reason": "needs_human"}
    return {"action": "halt", "reason": "unknown feature status %r" % (status,)}


def _decide_task(st: Dict[str, Any]) -> Dict[str, Any]:
    task = state.current_task(st)
    if task is None:
        return {"action": "feature_done"}
    ts, tid = task.get("status", schema.TS_PENDING), task.get("id")
    if ts in (schema.TS_PENDING, schema.TS_PLANNING):
        return {"action": "spawn_plan", "task": tid}
    if ts == schema.TS_IMPL:
        return {"action": "spawn_impl", "task": tid}
    if ts == schema.TS_REVIEW:
        return {"action": "review_tick", "kind": "impl", "task": tid}
    if ts == schema.TS_CLEAN:
        return {"action": "advance_task", "task": tid}
    return {"action": "halt", "reason": "unknown task status %r" % (ts,)}


def review_rounds_exceeded(st: Dict[str, Any]) -> bool:
    return int(st.get("review_rounds", 0)) >= schema.MAX_REVIEW_ROUNDS
