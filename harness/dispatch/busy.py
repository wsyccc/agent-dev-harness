"""Is another process running this dispatched session right now? (pure verdict + thin probes)

A watchdog that resumes a session (``claude -p --resume <id>``) while another process is still
running it makes two writers of one transcript and one work tree. That happens: a watchdog that was
restarted is not the parent of the turn its predecessor started, which may still be running; a
person may have taken the session over interactively. So every resume asks first. Three legs,
any one = busy:

1. **session id**: a Claude Code process whose argv contains the session id as a whole word
   (``--resume <id>`` / ``--session-id <id>``) — never a substring, never a non-agent process that
   merely mentions it (``grep``, a shell);
2. **work tree**: another Claude Code process whose cwd is inside the dispatch work tree
   (``claude --continue`` and an interactive ``/resume`` carry no id; two sessions editing one tree
   collide just the same). A pid whose cwd cannot be read does not count;
3. **transcript being written**: written within :data:`TRANSCRIPT_FRESH_S` and the last write is
   not the watchdog's own turn. A fallback for process tables that hide things; a long tool call
   leaves the transcript still, so this leg proves "busy", never "free".

The process table cannot be read -> ``unknown`` (the watchdog does not resume on "unknown"; it waits
and gives up after a bound).
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

BUSY, FREE, UNKNOWN = "busy", "free", "unknown"
TRANSCRIPT_FRESH_S = 120
OWN_SLACK_S = 2
CMD_SHOW = 160
AGENT_NAMES = frozenset({"claude"})
_RUNTIMES = frozenset({"node", "bun", "deno"})


@dataclass(frozen=True)
class Occupancy:
    state: str
    pids: Tuple[int, ...] = ()
    evidence: Tuple[str, ...] = ()

    @property
    def free(self) -> bool:
        return self.state == FREE

    def why(self) -> str:
        return "; ".join(self.evidence)


def parse_ps(ps_text: Optional[str]) -> Optional[List[Tuple[int, str]]]:
    """``ps -ww -Ao pid=,command=`` -> ``[(pid, command)]``; None stays None (ps failed)."""
    if ps_text is None:
        return None
    rows = []
    for line in ps_text.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit():
            rows.append((int(parts[0]), parts[1]))
    return rows


def is_agent(cmd: str, names: Iterable[str] = AGENT_NAMES) -> bool:
    """The executable is Claude Code (``claude …``, or a JS runtime running a ``claude`` CLI script)."""
    words = cmd.split()
    if not words:
        return False
    names = set(names)
    head = os.path.basename(words[0])
    if head in names:
        return True
    return head in _RUNTIMES and len(words) > 1 and any(n in os.path.basename(words[1]) or "claude-code" in words[1]
                                                        for n in names)


def _under(path: str, root: str) -> bool:
    if not path or not root:
        return False
    p, r = os.path.normpath(path), os.path.normpath(root)
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def judge(*, session_id: str, worktree: str, rows: Optional[Sequence[Tuple[int, str]]], cwds: Mapping[int, str],
          transcript_idle_s: Optional[float], last_uuid: str = "", own_uuid: str = "",
          own_idle_s: Optional[float] = None, names: Iterable[str] = AGENT_NAMES) -> Occupancy:
    """Pure. ``cwds``: ``{pid: cwd}`` of agent processes (unreadable ones absent); ``transcript_idle_s``:
    seconds since the transcript (or its sidecar) was last written, None = no transcript;
    ``own_uuid`` / ``own_idle_s``: the watchdog's own last turn (its last record / seconds since it ended)."""
    pids: List[int] = []
    ev: List[str] = []
    sid = (session_id or "").strip()
    if rows is not None:
        for pid, cmd in rows:
            if sid and sid in cmd.split() and is_agent(cmd, names):
                pids.append(pid)
                ev.append("pid %d runs this session (`%s`)" % (pid, cmd[:CMD_SHOW]))
        for pid, cmd in rows:
            if pid not in pids and _under(cwds.get(pid, ""), worktree) and is_agent(cmd, names):
                pids.append(pid)
                ev.append("pid %d works in the dispatch work tree (`%s`)" % (pid, cmd[:CMD_SHOW]))
    own_wrote_last = bool(own_uuid and last_uuid == own_uuid) or (
        own_idle_s is not None and transcript_idle_s is not None and transcript_idle_s >= own_idle_s - OWN_SLACK_S)
    writing = transcript_idle_s is not None and transcript_idle_s < TRANSCRIPT_FRESH_S and not own_wrote_last
    if writing:
        ev.append("the transcript was written %ds ago, not by the watchdog's own turn" % max(0, int(transcript_idle_s)))
    if pids or writing:
        return Occupancy(BUSY, tuple(pids), tuple(ev))
    if rows is None:
        return Occupancy(UNKNOWN, (), ("cannot read the process table",))
    return Occupancy(FREE)


def ps_text(timeout_s: float = 10.0) -> Optional[str]:
    try:
        p = subprocess.run(["ps", "-ww", "-Ao", "pid=,command="], capture_output=True, text=True,
                           errors="replace", timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        return None
    return p.stdout if p.returncode == 0 else None


def cwds_of(pids: Iterable[int], timeout_s: float = 10.0) -> Dict[int, str]:
    """``{pid: cwd}`` for the pids whose cwd can be read (``/proc`` where it exists, else ``lsof``)."""
    pids = [int(p) for p in pids]
    out: Dict[int, str] = {}
    if not pids:
        return out
    if os.path.isdir("/proc/self"):
        for pid in pids:
            try:
                out[pid] = os.readlink("/proc/%d/cwd" % pid)
            except OSError:
                continue
        return out
    try:
        p = subprocess.run(["lsof", "-a", "-d", "cwd", "-Fpn", "-p", ",".join(map(str, pids))],
                           capture_output=True, text=True, errors="replace", timeout=timeout_s)
    except (OSError, subprocess.SubprocessError):
        return out
    cur = None
    for line in p.stdout.splitlines():
        if line.startswith("p") and line[1:].isdigit():
            cur = int(line[1:])
        elif line.startswith("n") and cur is not None:
            out[cur] = line[1:]
    return out
