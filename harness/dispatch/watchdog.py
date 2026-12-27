"""Watchdog for an unattended agent session: keep it going until it says it is done or blocked.

A dispatched session (``claude -p`` in its own work tree) stops for reasons that have nothing to do
with its task: a usage limit, an overloaded API, a turn that ended without running the finish
command. Nobody is watching, so the watchdog does — and it never improvises. Each tick it reads
facts (finish marker, who else runs the session, the transcript state of :mod:`.session`) and asks
the pure :func:`decide` what to do:

========================= ============================================================ ==============
situation                  action                                                       bound
========================= ============================================================ ==============
finish marker written      exit with it (``done: …`` / ``blocked: …`` / ``stopped``)
someone else runs it       only watch (two writers of one transcript = corruption);     time
                           blocked after ``max_busy_s`` (nobody would hear otherwise)
cannot tell who runs it    only watch; give up (blocked) after ``unknown_max_s``         time
no transcript / empty one  poll; blocked after ``no_transcript_max_s`` (the first turn    time
                           never started, or the config directory is not the one the
                           sessions write to)
a kick is queued           resume now (a repair round, a person's "resume")
LIMITED                    sleep until the reset (+buffer; ``core.ratelimit.next_wait_s``,  6 h per wait,
                           backoff when the announced reset already passed), resume;    ``max_limited_s``
                           blocked once the time slept on limits adds up to             in total
                           ``max_limited_s`` with no real work in between (a resumed
                           turn of ``worked_turn_s`` or more, or a hand resume, resets)
TRANSIENT                  short backoff ladder, resume
AUTH / FATAL               blocked (waiting cannot fix it / resuming makes it worse)
ENDED, idle                nudge (resume with a "finish or block" prompt); quickly when
                           the watchdog's own turn ended without the finish command
ACTIVE, idle very long     nudge (the process may have died mid-tool); long threshold
========================= ============================================================ ==============

Bounds: every resume except one after a usage limit counts toward ``max_rounds``; ``no_progress_max``
resumes in a row that leave the transcript unchanged end in ``blocked``; every kind of waiting has
a time bound (table) — no state polls or sleeps forever, and ``blocked`` is what reaches a person
(the dispatch notify command). Waits sleep in wall-clock chunks (a laptop that slept
does not oversleep a whole chunk) and are cut short when the finish marker appears or the
transcript moves (someone resumed by hand: the watchdog's resume is dropped, it goes back to
watching). While waiting it sends no request: the reset time comes from the transcript, it is not
probed. A usage limit is not a failure: it does not count as "no progress".

Account switching is not here: a runner that picks another account is injected through
:class:`WatchIO` ``run_turn`` (the watchdog only knows that a turn ran and what the transcript says).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Optional, Protocol, Tuple

from ..core import ratelimit
from . import busy as B
from . import session as S

DONE, BLOCKED, STOPPED = "done", "blocked", "stopped"
MARKERS = (DONE, BLOCKED, STOPPED)
POLL, RESUME, SLEEP_RESUME, BLOCK, EXIT = "poll", "resume", "sleep-resume", "block", "exit"
MAX_SLEEP_CHUNK_S = 60


@dataclass(frozen=True)
class Limits:
    poll_s: float = 30
    nudge_idle_s: float = 1200          # ENDED, not the watchdog's own turn
    own_nudge_s: float = 120            # ENDED by the watchdog's own turn without the finish command
    active_factor: float = 3            # ACTIVE: max(nudge_idle_s * factor, active_min_s)
    active_min_s: float = 3600
    unknown_max_s: float = 1800
    max_busy_s: float = 21600           # another process runs the session/worktree this long -> blocked
    no_transcript_max_s: float = 1800   # no transcript (or an empty one) this long -> blocked
    max_limited_s: float = 172800       # usage-limit waits adding up to this -> blocked
    worked_turn_s: float = 600          # a resumed turn this long did real work (resets max_limited_s)
    transient_wait_s: Tuple[int, ...] = (120, 300, 900, 1800)
    no_progress_max: int = 3
    max_rounds: int = 30


@dataclass
class Counters:
    rounds: int = 0
    no_progress: int = 0
    transient_n: int = 0
    backoff_n: int = 0
    unknown_since: Optional[float] = None
    busy_since: Optional[float] = None        # monotonic: first tick of the current BUSY stretch
    quiet_since: Optional[float] = None       # monotonic: first tick without a (non-empty) transcript
    limited_wait_s: float = 0.0               # time slept on usage limits since the last real work
    own_last_uuid: str = ""
    own_ended_at: Optional[float] = None      # wall time the watchdog's last turn ended


@dataclass(frozen=True)
class Action:
    kind: str
    reason: str = ""
    until: Optional[datetime] = None
    backoff_n: Optional[int] = None     # new value to store (LIMITED)
    transient_n: Optional[int] = None   # new value to store (TRANSIENT)
    counts: bool = True                 # counts toward max_rounds (a usage limit does not)


def decide(*, marker: Optional[Tuple[str, str]], occ: B.Occupancy, have_transcript: bool, st: S.SessionState,
           idle_s: float, kick: str, c: Counters, now: datetime, mono: float, lim: Limits) -> Action:
    """Pure. ``marker`` = (kind, note) of a finish marker; ``idle_s`` = seconds since the transcript
    (or its sidecar) was last written; ``mono`` = a monotonic clock for ``unknown_since``."""
    if marker:
        return Action(EXIT, "%s: %s" % marker if marker[1] else marker[0])
    if occ.state == B.BUSY:
        if c.busy_since is not None and mono - c.busy_since >= lim.max_busy_s:
            return Action(BLOCK, "another process has run this session or work tree for %dmin without a "
                                 "finish marker (%s); check it, then resume the job"
                          % (int((mono - c.busy_since) // 60), occ.why()))
        return Action(POLL, "busy: " + occ.why())
    if occ.state == B.UNKNOWN:
        if c.unknown_since is not None and mono - c.unknown_since >= lim.unknown_max_s:
            return Action(BLOCK, "could not tell for %ds whether another process runs this session (%s); "
                                 "not resuming blind" % (int(mono - c.unknown_since), occ.why()))
        return Action(POLL, "unknown: " + occ.why())
    if (not have_transcript or st.state == S.EMPTY) and c.quiet_since is not None \
            and mono - c.quiet_since >= lim.no_transcript_max_s:
        return Action(BLOCK, "no session transcript for %dmin: the first turn did not start, or the "
                             "sessions write somewhere else than HARNESS_CLAUDE_CONFIG_DIR"
                      % int((mono - c.quiet_since) // 60))
    if not have_transcript:
        return Action(POLL, "no transcript yet")
    if kick:
        return Action(RESUME, kick)
    if st.state == S.LIMITED:
        if c.limited_wait_s >= lim.max_limited_s:
            return Action(BLOCK, "the usage limit has not lifted after %dh of waiting: %s"
                          % (int(c.limited_wait_s // 3600), st.detail))
        ahead = (st.resets_at - now).total_seconds() if st.resets_at else None
        wait, nxt = ratelimit.next_wait_s(ahead, c.backoff_n)
        return Action(SLEEP_RESUME, "usage limit", until=now + timedelta(seconds=wait), backoff_n=nxt, counts=False)
    if st.state == S.AUTH:
        return Action(BLOCK, "authentication failed; waiting cannot fix it: " + st.detail)
    if st.state == S.FATAL:
        return Action(BLOCK, "permanent API error; resuming would make it worse: " + st.detail)
    if st.state == S.TRANSIENT:
        wait = lim.transient_wait_s[min(c.transient_n, len(lim.transient_wait_s) - 1)]
        return Action(SLEEP_RESUME, "transient API error", until=now + timedelta(seconds=wait),
                      transient_n=c.transient_n + 1)
    if st.state == S.ENDED:
        own = bool(st.uuid) and st.uuid == c.own_last_uuid
        if idle_s >= (lim.own_nudge_s if own else lim.nudge_idle_s):
            return Action(RESUME, "ended without the finish command (idle %dmin)" % int(idle_s // 60))
    if st.state == S.ACTIVE and idle_s >= max(lim.nudge_idle_s * lim.active_factor, lim.active_min_s):
        return Action(RESUME, "no activity for %dmin" % int(idle_s // 60))
    return Action(POLL, st.state)


def _since(prev: Optional[float], cond: bool, now: float) -> Optional[float]:
    """Start of the current stretch in which ``cond`` holds (None when it does not hold now)."""
    if not cond:
        return None
    return prev if prev is not None else now


class WatchIO(Protocol):
    """Everything the loop touches (tests inject a fake; ``dispatch/jobs.py`` has the real one)."""

    def marker(self) -> Optional[Tuple[str, str]]: ...
    def write_marker(self, kind: str, note: str) -> None: ...
    def occupancy(self, c: Counters) -> B.Occupancy: ...
    def state(self) -> Tuple[S.SessionState, Optional[str]]: ...
    def idle_s(self, path: str) -> float: ...
    def run_turn(self, prompt: str) -> int: ...
    def log(self, event: str, **fields) -> None: ...
    def now(self) -> datetime: ...
    def mono(self) -> float: ...
    def wall(self) -> float: ...
    def sleep(self, seconds: float) -> None: ...


@dataclass
class Watchdog:
    io: WatchIO
    resume_prompt: str
    lim: Limits = field(default_factory=Limits)
    c: Counters = field(default_factory=Counters)
    kick: str = ""

    def step(self) -> Optional[str]:
        """One tick. None = keep going; a string = exit reason."""
        mk = self.io.marker()
        occ = B.Occupancy(B.FREE) if mk else self.io.occupancy(self.c)
        mono = self.io.mono()
        self.c.unknown_since = _since(self.c.unknown_since, occ.state == B.UNKNOWN, mono)
        self.c.busy_since = _since(self.c.busy_since, occ.state == B.BUSY, mono)
        st, path = self.io.state()
        # not FREE-only: a FREE/UNKNOWN flicker must not restart this clock (nor the unknown one this)
        self.c.quiet_since = _since(self.c.quiet_since, occ.state != B.BUSY and (path is None or st.state == S.EMPTY),
                                    mono)
        idle = self.io.idle_s(path) if path else 0.0
        a = decide(marker=mk, occ=occ, have_transcript=path is not None, st=st, idle_s=idle, kick=self.kick,
                   c=self.c, now=self.io.now(), mono=mono, lim=self.lim)
        if a.kind == EXIT:
            return a.reason
        if a.kind == POLL:
            self.io.sleep(self.lim.poll_s)
            return None
        if a.kind == BLOCK:
            return self._block(a.reason)
        if a.kind == SLEEP_RESUME:
            if a.backoff_n is not None:
                self.c.backoff_n = a.backoff_n
            if a.transient_n is not None:
                self.c.transient_n = a.transient_n
            self.io.log("wait", reason=a.reason, until=a.until.isoformat(timespec="seconds"), detail=st.detail[:200])
            t0 = self.io.now()
            how = self.sleep_until(a.until, st.uuid)
            if not a.counts:                            # only the time really slept on a usage limit
                self.c.limited_wait_s += max(0.0, (self.io.now() - t0).total_seconds())
            if how != "ok":
                if how == "progress":
                    self.c.limited_wait_s = 0.0         # someone resumed it and it moved
                self.io.log("wait_interrupted", by=how)
                return None
        return self._resume(a.reason, st.uuid, count=a.counts)

    def sleep_until(self, target: datetime, baseline_uuid: str) -> str:
        """'ok' at ``target``; 'marker' / 'progress' when cut short."""
        while True:
            if self.io.marker():
                return "marker"
            st, _ = self.io.state()
            if st.uuid and st.uuid != baseline_uuid:
                return "progress"
            left = (target - self.io.now()).total_seconds()
            if left <= 0:
                return "ok"
            self.io.sleep(min(MAX_SLEEP_CHUNK_S, left))

    def _block(self, note: str) -> str:
        self.io.write_marker(BLOCKED, note)
        self.io.log("blocked", note=note[:300])
        return "%s: %s" % (BLOCKED, note)

    def _resume(self, reason: str, before_uuid: str, count: bool = True) -> Optional[str]:
        if count and self.c.rounds >= self.lim.max_rounds:
            return self._block("%d resume rounds used without a finish marker" % self.c.rounds)
        if not self.io.occupancy(self.c).free:          # re-check right before starting a writer
            self.io.sleep(self.lim.poll_s)
            return None
        self.c.rounds += 1 if count else 0
        self.io.log("resume", reason=reason, round=self.c.rounds)
        started = self.io.mono()                        # monotonic: a sleeping laptop is not work
        rc = self.io.run_turn(self.resume_prompt + "\n\n(watchdog: %s)" % reason)
        self.c.own_ended_at = self.io.wall()
        if self.io.mono() - started >= self.lim.worked_turn_s:
            self.c.limited_wait_s = 0.0                 # the turn did real work before any new limit
        after, _ = self.io.state()
        if after.state == S.EMPTY or after.uuid == before_uuid:
            self.c.no_progress += 1
            self.io.log("no_progress", count=self.c.no_progress, rc=rc)
            if self.c.no_progress >= self.lim.no_progress_max:
                return self._block("%d resumes in a row changed nothing (rc=%s)" % (self.c.no_progress, rc))
            self.io.sleep(self.lim.poll_s)
            return None
        self.c.no_progress = 0
        self.kick = ""                                  # only now: a turn that never ran delivered nothing
        self.c.own_last_uuid = after.uuid
        if after.state != S.TRANSIENT:
            self.c.transient_n = 0
        if after.state != S.LIMITED:
            self.c.backoff_n = 0
            self.c.limited_wait_s = 0.0
        return None

    def run(self) -> str:
        while True:
            why = self.step()
            if why:
                self.io.log("exit", reason=why)
                return why


def append_event(path: str, event: str, **fields) -> None:
    """One JSON line per event (``events.jsonl`` of a job)."""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    rec = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "event": event, **fields}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
