"""May a new task take this pod? — the one occupancy verdict shared by launcher, scheduler and watcher.

A *pod* is a long-lived workspace (its own clones + a ``state.json``) in which one headless agent
session works on one card at a time.

The incident that created this module: the launcher only checked occupancy when *auto-picking* a
pod. With an explicit ``pod=p1`` it went straight to "reset the workspace". A pod paused at the
plan-approval gate has a clean tree (no code written yet), so the "refuse if there is unpushed work"
safety net did nothing, and a live pod's plan and session were silently wiped.

Two legs; either one means *occupied*:

1. ``status`` not in ``FREE_STATUS`` (missing / empty means idle). Every active status, ``fixing``,
   and ``needs_human`` (a human is about to answer in a thread) hold context that must not be lost;
2. a live agent process whose cwd is inside the pod — even if ``state.json`` says idle (the session
   may still be finishing, or someone wrote ``idle`` while it ran).

Conservative failure: unreadable ``state.json`` -> occupied; a process probe that cannot see cwd ->
occupied but *uncertain*. The uncertain kind is separate because "try another pod" is useless advice
when the probe is broken for every pod — the caller must fix the probe instead. And it gets its own
exit code because "someone is working, stay quiet" (certain) must never be the silent outcome of a
broken probe.
"""
from __future__ import annotations

from typing import NamedTuple, Optional

ST_IDLE = "idle"
ST_DONE = "done"
FREE_STATUS = frozenset({ST_IDLE, ST_DONE})
ACTIVE_STATUS = frozenset({"working", "awaiting_plan", "awaiting_owner", "awaiting_review",
                           "awaiting_selftest"})

KIND_FREE = "free"
KIND_ACTIVE = "active"
KIND_BUSY_STATUS = "busy_status"
KIND_UNREADABLE = "unreadable_state"
KIND_LIVE_AGENT = "live_agent"
KIND_PROBE_UNCERTAIN = "probe_uncertain"

LIVE_RC_FREE, LIVE_RC_LIVE, LIVE_RC_UNSURE = 0, 3, 4


class LiveProbe(NamedTuple):
    live: bool
    detail: str
    certain: bool = True


class Occupancy(NamedTuple):
    occupied: bool
    kind: str
    reason: str


def live_agent_rc(probe: LiveProbe) -> int:
    if not probe.live:
        return LIVE_RC_FREE
    return LIVE_RC_LIVE if probe.certain else LIVE_RC_UNSURE


def decide(state: Optional[dict], probe: LiveProbe) -> Occupancy:
    """``state`` is the parsed ``state.json`` or ``None`` when it could not be read/parsed."""
    if state is None:
        return Occupancy(True, KIND_UNREADABLE, "state.json unreadable - treating as occupied")
    status = str(state.get("status") or ST_IDLE)
    if status == "null":
        status = ST_IDLE
    if status in ACTIVE_STATUS:
        return Occupancy(True, KIND_ACTIVE, "status=%s" % status)
    if status not in FREE_STATUS:
        return Occupancy(True, KIND_BUSY_STATUS, "status=%s holds context that must not be dropped" % status)
    if probe.live:
        kind = KIND_LIVE_AGENT if probe.certain else KIND_PROBE_UNCERTAIN
        return Occupancy(True, kind, probe.detail)
    return Occupancy(False, KIND_FREE, "status=%s, no live agent" % status)
