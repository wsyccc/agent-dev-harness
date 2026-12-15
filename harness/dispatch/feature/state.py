"""``feature_state.json`` access — a thin layer over :mod:`harness.core.statestore`."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from ...core import statestore
from . import schema


def load(path: str) -> Dict[str, Any]:
    return statestore.load_lenient(path)


def merge(path: str, updates: Dict[str, Any], *, create_ok: bool = False) -> Dict[str, Any]:
    return statestore.merge(path, updates, append_keys=schema.APPEND_KEYS, create_ok=create_ok)


def init(path: str, feature: str, *, repos: List[str], card_id: str = "", branch: str = "") -> Dict[str, Any]:
    return merge(path, {
        "feature": feature, "status": schema.FS_DISCUSSING, "card_id": card_id, "branch": branch,
        "repos": list(repos), "feature_pr": {}, "pr_since_ts": {}, "design_status": "",
        "tasks": [], "current_task": None, "review_rounds": 0, "review_stall_ticks": 0,
        "impl_push_attempts": 0, "spawn_fail_attempts": 0, "last_push_error": "",
        "session_ids": {"A": None, "B": None, "C": None},
    }, create_ok=True)


def current_task(st: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The task ``current_task`` points at; else the first non-clean one; all clean -> None."""
    tasks: List[Dict[str, Any]] = st.get("tasks") or []
    cur = st.get("current_task")
    if cur is not None:
        for t in tasks:
            if t.get("id") == cur:
                return t
    return next((t for t in tasks if t.get("status") != schema.TS_CLEAN), None)


def next_pending_task(st: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """First non-clean task *after* the current one. Searching from the start instead would move
    backwards whenever an earlier task is reopened, and loop."""
    tasks: List[Dict[str, Any]] = st.get("tasks") or []
    cur, start = st.get("current_task"), 0
    if cur is not None:
        for i, t in enumerate(tasks):
            if t.get("id") == cur:
                start = i + 1
                break
    return next((t for t in tasks[start:] if t.get("status") != schema.TS_CLEAN), None)


def set_task_status(path: str, st: Dict[str, Any], task_id: Optional[str], status: str) -> Dict[str, Any]:
    tasks = [dict(t) for t in (st.get("tasks") or [])]
    for t in tasks:
        if t.get("id") == task_id:
            t["status"] = status
            break
    return merge(path, {"tasks": tasks})
