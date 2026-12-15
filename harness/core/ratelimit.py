"""How to read ``state["rate_limited_until"]`` — one verdict function for every reader.

The key used to be read in five places (watcher brake, self-test guard, re-drive, orphan check,
supervisor), each with its own ``st.get`` + ``fromisoformat`` + ``try/except``. They happened to agree
that ``null`` and "missing" mean "not limited" — but nothing enforced it. The day someone writes
``if "rate_limited_until" in st:`` at one call site, ``null`` silently becomes "paused" and that pod
stops forever while the other four sites look fine. Now there is one verdict and every reader
delegates to it.

Three states (do not add a fourth — callers branch on ``== BLOCKED``):

========= ========================================================= =============================
state     when                                                      caller does
========= ========================================================= =============================
NONE      missing / null / "" / 0 / False                           nothing
BLOCKED   the resume time is in the future                          skip this tick (bounded wait)
EXPIRED   the resume time has passed **or the value is unreadable**  work as usual, drop the key
========= ========================================================= =============================

A garbage value maps to EXPIRED, not BLOCKED, deliberately: rather do one extra round of work than
let an unreadable value silently pin a pod forever.

:func:`pause_phrase` exists because logs printed local-time timestamps next to a UTC resume time;
"paused until 22:45 UTC" logged at 15:45 local looked like a 7-hour pause that was in fact zero.
Logs must be self-evidently correct — nobody should do timezone arithmetic to read them.
"""
from __future__ import annotations

from datetime import datetime, timezone

NONE = "none"
BLOCKED = "blocked"
EXPIRED = "expired"
STATES = (NONE, BLOCKED, EXPIRED)


def _parse(value) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def pause_state(value, *, now=None) -> str:
    if not value:
        return NONE
    try:
        until = _parse(value)
        ref = now if now is not None else datetime.now(timezone.utc)
        return BLOCKED if ref < until else EXPIRED
    except (TypeError, ValueError):  # garbage, or naive-vs-aware comparison
        return EXPIRED


def is_paused(value, *, now=None) -> bool:
    return pause_state(value, now=now) == BLOCKED


def fmt_duration(sec) -> str:
    try:
        s = int(float(sec))
    except (TypeError, ValueError):
        return "0s"
    if s <= 0:
        return "0s"
    if s < 60:
        return "%ds" % s
    m = (s + 30) // 60
    if m < 60:
        return "%dmin" % m
    h, m = divmod(m, 60)
    return "%dh%dmin" % (h, m) if m else "%dh" % h


def pause_phrase(value, *, now=None) -> str:
    if not value:
        return "no pause recorded"
    try:
        until = _parse(value)
        ref = now if now is not None else datetime.now(timezone.utc)
        ahead = (until - ref).total_seconds()
    except (TypeError, ValueError):
        return "unreadable pause value (%s) - treated as not rate-limited" % (value,)
    if ahead <= 0:
        return "not paused - continuing next tick (wait 0s; usually an account was just switched)"
    return "paused until %s local time (%s from now)" % (
        until.astimezone().strftime("%Y-%m-%d %H:%M:%S"), fmt_duration(ahead))


# ── how long to wait after hitting a usage limit ──────────────────────────────────────────────
#: Never wait less (no busy retries) or more (a stale reset time must not pin work for a day).
MIN_WAIT_S = 300
MAX_WAIT_S = 21600
#: No reset time known at all.
DEFAULT_WAIT_S = 1800
#: After the announced reset: clock skew and server-side settling.
BUFFER_S = 120
#: The n-th consecutive time the announced reset was already in the past (the limit did not lift
#: when it said it would): back off instead of retrying at the floor forever. Last step = ceiling.
ELAPSED_BACKOFF_S = (300, 900, 2700, 8100, MAX_WAIT_S)


def next_wait_s(ahead_s, backoff_n: int = 0):
    """-> ``(seconds to wait, next backoff count)``. Pure; the one wait-length rule.

    ``ahead_s`` = (announced reset - now) in seconds, ``None`` = unknown:

    * unknown (or not a finite number) -> :data:`DEFAULT_WAIT_S`, backoff count unchanged (this has
      nothing to do with a reset time being wrong);
    * ``<= 0`` (the reset already passed and the limit is still there) -> the next step of
      :data:`ELAPSED_BACKOFF_S`, count + 1;
    * ``> 0`` -> until the reset plus :data:`BUFFER_S`, count reset to 0.

    The first and last cases are clamped to ``[MIN_WAIT_S, MAX_WAIT_S]``. A bad ``backoff_n`` counts
    as 0 (one extra try costs one request; a wrong long wait costs hours).
    """
    n = backoff_n if isinstance(backoff_n, int) and not isinstance(backoff_n, bool) and backoff_n >= 0 else 0
    try:
        ahead = None if ahead_s is None else float(ahead_s)
    except (TypeError, ValueError):
        ahead = None
    if ahead is None or ahead != ahead or ahead in (float("inf"), float("-inf")):
        return _clamp(DEFAULT_WAIT_S), n
    if ahead <= 0:
        return ELAPSED_BACKOFF_S[min(n, len(ELAPSED_BACKOFF_S) - 1)], n + 1
    return _clamp(ahead + BUFFER_S), 0


def _clamp(sec: float) -> int:
    return int(max(MIN_WAIT_S, min(float(sec), MAX_WAIT_S)))
