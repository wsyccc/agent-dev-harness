"""What happens next to one ticket — pure decisions, no IO.

A ticket is a *row* of the service state. Its ``phase``:

============ ====================================================================================
starting     claimed; the work tree and the agent are not started yet
working      an agent job is running (or finished and not looked at yet)
resuming     the agent has to continue with ``note`` as soon as a slot is free
review       the pull request is open and waits for people
needs_human  the agent cannot go on; a person answers in the ticket and marks it ready again
closed       the pull request was closed without merging; "ready" starts from scratch
done         merged
============ ====================================================================================

Merging is not in the table on purpose: only people merge.
"""
from __future__ import annotations

import re
from typing import Dict, Iterable, List, NamedTuple, Optional, Sequence

STARTING, WORKING, RESUMING = "starting", "working", "resuming"
REVIEW, NEEDS_HUMAN, CLOSED, DONE = "review", "needs_human", "closed", "done"
OCCUPIES_SLOT = frozenset({STARTING, WORKING})

MAX_ROUNDS = 10            # review rounds without a person marking the ticket ready again
MAX_PUSH_REJECTIONS = 3    # the repository's hooks (or the remote) refused the branch
MAX_DRIVER_RESTARTS = 5    # the job's driver died with no outcome (reboot, kill)
DRIVER_GRACE_S = 30.0      # a driver needs a moment to take its lock

_DEPENDS = re.compile(r"^[ \t>*-]*(?:depends on|blocked by)\b:?[ \t]*(.+)$", re.I | re.M)
_NUMBER = re.compile(r"#?([A-Za-z]+-\d+|\d+)\b")
_NOT_THE_AGENTS_FAULT = re.compile(
    r"could not resolve host|connection (?:refused|reset|timed out|closed)|operation timed out|"
    r"network is unreachable|could not read (?:username|password)|authentication failed|"
    r"permission denied \(publickey|permission to \S+ denied|repository not found|"
    r"the requested url returned error: (?:401|403|5\d\d)|unable to access|ssl_error|early eof", re.I)


class Action(NamedTuple):
    do: str                # wait | restart | publish | ask | finish | closed | continue | respond
    why: str = ""


def dependencies(body: str) -> List[str]:
    """``Depends on: #12, #15`` lines of a ticket -> ``["12", "15"]``."""
    out: List[str] = []
    for m in _DEPENDS.finditer(body or ""):
        # only the leading list: "Depends on #12 because of 3 bugs" names one ticket
        for part in re.split(r"\s*(?:,|;|\band\b)\s*", m.group(1).strip(), flags=re.I):
            n = _NUMBER.match(part)
            if not n:
                break
            if n.group(1) not in out:
                out.append(n.group(1))
    return out


def after_job(row: Dict, outcome: Optional[Dict], *, driver_alive: bool, since_spawn_s: float) -> Action:
    """A ``working`` ticket: what the state of its job means."""
    if outcome is None:
        if driver_alive or since_spawn_s < DRIVER_GRACE_S:
            return Action("wait")
        if int(row.get("restarts") or 0) >= MAX_DRIVER_RESTARTS:
            return Action("ask", "The job's driver died %d times without a result." % MAX_DRIVER_RESTARTS)
        return Action("restart")
    result = outcome.get("result")
    if result == "verified":
        return Action("publish")
    if result == "blocked":
        return Action("ask", _without_time(outcome.get("marker") or "") or "The agent stopped without a reason.")
    if result == "no_change":
        return Action("ask", "The agent finished without changing anything.")
    if result == "stopped":
        return Action("ask", "The job was stopped by hand.")
    return Action("ask", "The job ended as %s: %s" % (result, "; ".join(outcome.get("problems") or []) or "no details"))


def _without_time(marker: str) -> str:
    return re.sub(r"^\d{4}-\d\d-\d\dT\S+\s*", "", marker)


def after_publish(row: Dict, *, pr_state: Optional[str], ready: bool, feedback: Sequence[str],
                  settling: Sequence[str]) -> Action:
    """A ticket that waits for people. ``ready``: a person marked it ready again. ``feedback``: ids of the
    comments nobody answered yet; ``settling``: what they were a tick ago — a reviewer who is still writing
    gets one answer to everything, not one per comment."""
    if pr_state == "MERGED":
        return Action("finish")
    if pr_state == "CLOSED" and row["phase"] != CLOSED:
        return Action("closed")
    if ready:
        return Action("continue")
    if row["phase"] != REVIEW or not feedback or sorted(feedback) != sorted(settling):
        return Action("wait")
    if int(row.get("rounds") or 0) >= MAX_ROUNDS:
        return Action("ask", "There were %d review rounds; a person should look at where this is going." % MAX_ROUNDS)
    return Action("respond")


def push_failure(output: str) -> str:
    """``"infra"`` (nothing an agent can fix: network, credentials) or ``"rejected"`` (hook, tests,
    somebody else pushed to the branch)."""
    return "infra" if _NOT_THE_AGENTS_FAULT.search(output or "") else "rejected"


def schedule_view(ready: Iterable, rows: Dict[str, Dict], outside: Dict[str, Optional[str]]) -> List[Dict]:
    """The queue :func:`harness.pods.scheduler.plan` judges: the ready tickets plus everything they
    depend on. ``outside``: tracker status of prerequisites the service does not know (None = no such
    ticket). A prerequisite that needs a person is *waiting*, not failed: people do answer."""
    ready = list(ready)
    queue = [{"ticket": i.number, "depends_on": dependencies(i.body), "status": "queued", "order": _order(i.number)}
             for i in ready]
    known = {q["ticket"] for q in queue}
    for i in ready:
        for d in dependencies(i.body):
            if d in known:
                continue
            row = rows.get(d)
            if row is None and outside.get(d) is None:
                continue                                      # plan() reports it as unknown
            merged = (row or {}).get("phase") == DONE or outside.get(d) == "done"
            queue.append({"ticket": d, "depends_on": None, "status": "merged" if merged else "awaiting_review"})
            known.add(d)
    return queue


def _order(number: str) -> int:
    digits = re.sub(r"\D", "", number)
    return int(digits) if digits else 0
