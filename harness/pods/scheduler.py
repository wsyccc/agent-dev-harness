"""Deterministic DAG scheduler for a queue of tickets over a fleet of pods.

The first version of this was a markdown instruction ("sort by dependency, run independent ones in
parallel, wait for prerequisites to merge, then branch from main") that an LLM improvised every time,
plus a shell loop that stacked each ticket on the previous, *unreviewed* branch and never waited for
merges. Both are exactly the kind of logic that should never be improvised.

So the decision is one pure function, :func:`plan` (no IO, unit-tested with fake ticket states):

* tickets with no dependencies start immediately, in parallel, limited by idle pods;
* a ticket with dependencies starts only when **every** prerequisite is merged, and it branches from
  its own base (default ``main``) — never stacked on an unmerged branch;
* a failed or dangling prerequisite marks the dependant ``blocked`` (it can never get that code);
* a dependency cycle is fatal and reported with its path.

:func:`run_once` wires the plan to an IO adapter (:class:`FleetIO`) so the loop itself stays testable.
Merging is *not* the scheduler's job — it only observes merges to unlock successors.

Queue file (``queue.json``)::

    {"queue": [{"order": 1, "ticket": "101", "depends_on": null, "status": "queued",
                "from": "main", "pod": null, "prs": {}}]}
"""
from __future__ import annotations

from typing import Dict, Iterable, List, Optional, Protocol

SATISFIED = frozenset({"merged", "done"})
FAILED = frozenset({"needs_human", "failed", "launch_failed", "error", "timeout", "blocked"})
INFLIGHT = frozenset({"dispatched", "awaiting_review"})


def deps(t: dict) -> List[str]:
    d = t.get("depends_on")
    if not d:
        return []
    return [str(x) for x in d] if isinstance(d, (list, tuple)) else [str(d)]


def detect_cycle(tickets: List[dict]) -> Optional[List[str]]:
    """Iterative three-colour DFS (no recursion limit on large queues). Returns ``[a, b, …, a]`` or None.
    Dependencies on unknown tickets are not cycles (``plan`` reports them as blocked)."""
    by_id = {str(t["ticket"]): t for t in tickets}
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {k: WHITE for k in by_id}
    for root in by_id:
        if color[root] != WHITE:
            continue
        path = [root]
        stack = [(root, iter(deps(by_id[root])))]
        color[root] = GRAY
        while stack:
            node, it = stack[-1]
            advanced = False
            for d in it:
                if d not in by_id:
                    continue
                if color[d] == GRAY:
                    return path[path.index(d):] + [d]
                if color[d] == WHITE:
                    color[d] = GRAY
                    path.append(d)
                    stack.append((d, iter(deps(by_id[d]))))
                    advanced = True
                    break
            if not advanced:
                color[node] = BLACK
                stack.pop()
                path.pop()
    return None


def plan(tickets: List[dict], num_idle_pods: int) -> dict:
    """Pure scheduling decision for one tick.

    Returns ``{cycle, dispatch:[{ticket, from}], ready_no_pod, waiting, newly_blocked:[{ticket, reason}],
    all_settled}``.
    """
    by_id = {str(t["ticket"]): t for t in tickets}
    cyc = detect_cycle(tickets)
    if cyc:
        return {"cycle": cyc, "dispatch": [], "ready_no_pod": [], "waiting": [],
                "newly_blocked": [], "all_settled": False}
    ready, waiting, newly_blocked = [], [], []
    for t in tickets:
        if t.get("status") != "queued":
            continue
        ds = deps(t)
        missing = [d for d in ds if d not in by_id]
        failed = [d for d in ds if d in by_id and by_id[d].get("status") in FAILED]
        if missing:
            newly_blocked.append({"ticket": str(t["ticket"]), "reason": "unknown prerequisite: " + ",".join(missing)})
        elif failed:
            newly_blocked.append({"ticket": str(t["ticket"]), "reason": "prerequisite failed: " + ",".join(failed)})
        elif all(by_id[d].get("status") in SATISFIED for d in ds):
            ready.append(t)
        else:
            waiting.append(str(t["ticket"]))
    ready.sort(key=lambda t: (t.get("order", 1 << 30), str(t["ticket"])))
    n = max(0, num_idle_pods)
    dispatch = [{"ticket": str(t["ticket"]), "from": (str(t.get("from") or "").strip() or "main")}
                for t in ready[:n]]
    settled = SATISFIED | FAILED
    return {"cycle": None, "dispatch": dispatch, "ready_no_pod": [str(t["ticket"]) for t in ready[n:]],
            "waiting": waiting, "newly_blocked": newly_blocked,
            "all_settled": all(t.get("status") in settled for t in tickets)}


# ── IO seam ────────────────────────────────────────────────────────────────────────────────────

class FleetIO(Protocol):
    def idle_pods(self, exclude: Iterable[str]) -> List[str]: ...
    def launch(self, ticket: str, pod: str, base: str) -> bool: ...
    def pr_states(self, ticket: dict) -> Dict[str, str]: ...   # repo -> OPEN | MERGED | CLOSED
    def notify(self, message: str) -> None: ...


def refresh(tickets: List[dict], io: FleetIO) -> None:
    """Advance in-flight tickets from observed PR states (all merged -> merged; closed unmerged -> failed)."""
    for t in tickets:
        if t.get("status") not in INFLIGHT or not t.get("prs"):
            continue
        states = io.pr_states(t)
        if states and all(s == "MERGED" for s in states.values()):
            t["status"] = "merged"
        elif any(s == "CLOSED" for s in states.values()):
            t["status"] = "failed"
            io.notify("ticket %s: a PR was closed without merging" % t["ticket"])


def run_once(queue: dict, io: FleetIO) -> dict:
    """One scheduler tick: refresh, plan, apply. Mutates and returns ``queue``'s decision."""
    tickets = queue["queue"]
    refresh(tickets, io)
    busy = [t["pod"] for t in tickets if t.get("status") in INFLIGHT and t.get("pod")]
    pods = io.idle_pods(exclude=busy)
    decision = plan(tickets, len(pods))
    if decision["cycle"]:
        io.notify("dependency cycle: " + " -> ".join(decision["cycle"]))
        return decision
    by_id = {str(t["ticket"]): t for t in tickets}
    for b in decision["newly_blocked"]:
        by_id[b["ticket"]]["status"] = "blocked"
        io.notify("ticket %s blocked: %s" % (b["ticket"], b["reason"]))
    for d, pod in zip(decision["dispatch"], pods):
        t = by_id[d["ticket"]]
        if io.launch(d["ticket"], pod, d["from"]):
            t.update(status="dispatched", pod=pod)
        else:
            t["status"] = "launch_failed"
            io.notify("ticket %s: launch on %s failed" % (d["ticket"], pod))
    return decision
