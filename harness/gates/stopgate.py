"""May a headless agent session end its turn now? (pure verdict for a Claude Code ``Stop`` hook)

The incident: a headless agent (``claude -p``, nobody watching) ran the full pre-push suite in the
foreground. It outlived the tool's foreground time limit, Claude Code moved it to the background
on its own, and the agent wrote "I'll be re-invoked when it finishes" and ended its turn. A
headless process exits when its turn ends, so the background push was killed with it: two
commits never reached the remote, and nothing said so until a watchdog noticed half an hour later.

Nothing in the ``PreToolUse`` payload shows this (the agent never asked for a background run). The
``Stop`` payload does: it carries Claude Code's own register of live background tasks
(``background_tasks``: ``[{id, type, status, description, command | agent_type …}]``, only live
ones; ``[]`` when none). So the rule lives at the moment the turn wants to end:

* not headless (``CLAUDE_CODE_ENTRYPOINT`` is not one of :data:`HEADLESS_ENTRYPOINTS`) -> allow:
  in an interactive session a person decides what happens to background work;
* headless and the payload has no ``background_tasks`` list (older Claude Code, other event
  shapes) -> allow **with a warning line**: "cannot tell" is not "nothing is running";
* headless and some task is not in :data:`TERMINAL_STATUSES` -> **block** (the hook prints
  ``{"decision": "block", "reason": …}``), naming every task id and the way forward: wait for it in
  the foreground, then finish; or stop it and report that the step did not complete.

``stop_hook_active`` does not exempt: an agent that only says one more sentence and tries to stop
again must be blocked again. Claude Code caps consecutive Stop blocks itself; counting here would
be a second, competing bound. Register the hook on ``Stop`` only — when a *subagent* stops, its
parent session is still alive and nothing is killed.

Failure direction: an unreadable payload or an internal error -> allow (the hook writes a trace
line); a gate that traps a session forever is worse than one that misses a case.
"""
from __future__ import annotations

from typing import Any, List, Mapping, NamedTuple

TASKS_KEY = "background_tasks"
#: Claude Code's entrypoint value for headless ``claude -p`` runs.
HEADLESS_ENTRYPOINTS = frozenset({"sdk-cli"})
TERMINAL_STATUSES = frozenset({"completed", "failed", "killed", "stopped"})

ALLOW, BLOCK = "allow", "block"
WHY_INTERACTIVE = "interactive"
WHY_NOTHING_RUNNING = "nothing-running"
WHY_UNREPORTED = "tasks-unreported"
WHY_IN_FLIGHT = "in-flight"


class Task(NamedTuple):
    id: str
    type: str
    status: str
    description: str
    detail: str


class Decision(NamedTuple):
    action: str      # ALLOW | BLOCK
    why: str
    message: str     # BLOCK: the reason shown to the agent; ALLOW: an optional warning line


def is_headless(entrypoint: Any) -> bool:
    return str(entrypoint or "").strip() in HEADLESS_ENTRYPOINTS


def _s(v: Any) -> str:
    return "" if v is None else str(v).strip()


def in_flight(tasks: Any) -> List[Task]:
    """Tasks whose status is not terminal. Malformed entries count as running (with ``?``)."""
    if not isinstance(tasks, list):
        return []
    out: List[Task] = []
    for t in tasks:
        if not isinstance(t, Mapping):
            out.append(Task("?", "?", "?", "", repr(t)[:80]))
            continue
        status = _s(t.get("status")).lower() or "?"
        if status in TERMINAL_STATUSES:
            continue
        detail = _s(t.get("command") or t.get("agent_type") or t.get("name"))
        out.append(Task(_s(t.get("id")) or "?", _s(t.get("type")) or "?", status,
                        _s(t.get("description")), detail))
    return out


def block_message(tasks: List[Task]) -> str:
    lines = ["Do not end this turn yet: this is a headless session (nobody is waiting on it), and "
             "%d background task(s) are still running:" % len(tasks)]
    for t in tasks:
        desc = (" \"%s\"" % t.description) if t.description else ""
        detail = (" `%s`" % t.detail[:120]) if t.detail else ""
        lines.append("  - %s [%s/%s]%s%s" % (t.id, t.type, t.status, desc, detail))
    lines += [
        "When the turn ends the process exits and these tasks are killed with it.",
        "Way forward:",
        "  1. wait for each task in the foreground until it finishes (re-run the wait if it times out);",
        "  2. only then finish the work that depends on it (push, open the PR, report);",
        "  3. if the task is no longer needed, stop it explicitly and say in your report that this",
        "     step did not complete - never report it as done.",
    ]
    return "\n".join(lines)


def decide(*, entrypoint: Any, payload: Any) -> Decision:
    """Pure: no environment, no files. ``entrypoint`` = ``CLAUDE_CODE_ENTRYPOINT``."""
    if not is_headless(entrypoint):
        return Decision(ALLOW, WHY_INTERACTIVE, "")
    raw = payload.get(TASKS_KEY) if isinstance(payload, Mapping) else None
    if not isinstance(raw, list):
        return Decision(ALLOW, WHY_UNREPORTED,
                        "the Stop payload has no `%s` list: cannot tell whether background tasks are "
                        "running (allowing; this is not the same as 'none')" % TASKS_KEY)
    running = in_flight(raw)
    if not running:
        return Decision(ALLOW, WHY_NOTHING_RUNNING, "")
    return Decision(BLOCK, WHY_IN_FLIGHT, block_message(running))
