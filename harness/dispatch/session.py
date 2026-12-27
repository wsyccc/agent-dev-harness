"""Where does a headless Claude Code session stand? — read from its transcript (pure + a tail reader).

A watchdog must not guess whether a session is working, finished, rate-limited or broken; the
session's own transcript says so. Claude Code writes ``<config dir>/projects/<cwd key>/<session
id>.jsonl``, one JSON record per line. Only the **last dialog record** (``type`` user / assistant,
not a sidechain, not ``isMeta``, with a ``message``) matters:

=========== =========================================================== =========================
state        last dialog record                                          watchdog does
=========== =========================================================== =========================
ACTIVE       a user message / tool result, or an unfinished assistant    nothing (nudge only after
             message: the session is working (or was killed mid-work)    a long silence)
ENDED        an assistant message with a final ``stop_reason``           nudge if it ended without
                                                                         running the finish command
LIMITED      an API error record with usage-limit data                   sleep until the reset,
             (``quotaLimits``) or a usage-limit banner                   then resume
TRANSIENT    any other API error record (overload, network, 429 without  short backoff, resume
             quota data)
AUTH         401 / authentication failure                                stop: waiting cannot fix it
FATAL        400 / 413 / context too long                                stop: resuming makes it worse
EMPTY        no dialog record                                            wait for one
=========== =========================================================== =========================

The reset time comes from the structured ``quotaLimits.resetsAt`` (epoch seconds) only; a banner
without it gives ``resets_at=None`` and the caller uses the default wait. Guessing a time from
banner prose in an unknown timezone is how waits end up wrong by hours.

Normally only the tail of the file is read (:data:`TAIL_BYTES`): transcripts grow to tens of
megabytes and the last record is at the end. A single record can be bigger than the tail, though (one
huge tool result); when the tail holds no record of the wanted kind, a larger one is read, up to the
whole file. "Nothing in the tail" must not read as "no transcript": the watchdog would give up on a
live session. Records are separated by ``\\n`` only — JSON strings may contain U+2028 and other
characters that ``str.splitlines`` also breaks on.
"""
from __future__ import annotations

import glob
import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, List, Optional

ACTIVE, ENDED, LIMITED, TRANSIENT, AUTH, FATAL, EMPTY = (
    "active", "ended", "limited", "transient", "auth", "fatal", "empty")
STATES = (ACTIVE, ENDED, LIMITED, TRANSIENT, AUTH, FATAL, EMPTY)
TAIL_BYTES = 512 * 1024
TAIL_GROWTH = 8                     # next size to try when the tail holds nothing usable
FINAL_STOP_REASONS = frozenset({"end_turn", "stop_sequence", "max_tokens"})

LIMIT_BANNER_RE = re.compile(r"you['’]?ve\s+hit\s+your\s+(?:[\w-]+\s+){0,2}limit"
                             r"|(?:session|usage|weekly|message)\s+limit\b[^\n]*\bresets?\b", re.I)
AUTH_RE = re.compile(r"invalid (?:x-)?api[ -]key|authentication[_ ](?:error|failed)|oauth token (?:has )?expired"
                     r"|please run /login|not logged in", re.I)
FATAL_RE = re.compile(r"prompt is too long|context (?:window|length) exceeded|invalid_request_error"
                      r"|request too large|maximum context length", re.I)


@dataclass(frozen=True)
class SessionState:
    state: str
    at: Optional[datetime] = None          # time of the last dialog record (UTC)
    resets_at: Optional[datetime] = None   # LIMITED only; None = unknown
    detail: str = ""                       # error text / last words (truncated)
    uuid: str = ""                         # uuid of the last dialog record: "did anything happen since?"


def _ts(rec: dict) -> Optional[datetime]:
    v = rec.get("timestamp")
    if not isinstance(v, str):
        return None
    try:
        d = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return d if d.tzinfo else None


def _text(rec: dict) -> str:
    c = rec["message"].get("content") if isinstance(rec.get("message"), dict) else None
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(str(x.get("text") or "") for x in c if isinstance(x, dict) and x.get("type") == "text")
    return ""


def quota_resets_at(rec: Any) -> Optional[datetime]:
    q = rec.get("quotaLimits") if isinstance(rec, dict) else None
    ra = q.get("resetsAt") if isinstance(q, dict) else None
    if isinstance(ra, bool) or not isinstance(ra, (int, float)) or not ra > 0:
        return None
    try:
        return datetime.fromtimestamp(float(ra), tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def classify_record(rec: dict) -> SessionState:
    at, uuid = _ts(rec), str(rec.get("uuid") or "")
    if rec.get("type") == "user":
        return SessionState(ACTIVE, at=at, uuid=uuid)
    text = _text(rec)
    if rec.get("isApiErrorMessage"):
        err = str(rec.get("error") or "")
        status = rec.get("apiErrorStatus")
        both = (text + " " + err).strip()
        q = rec.get("quotaLimits")
        if (isinstance(q, dict) and (q.get("status") == "rejected" or quota_resets_at(rec))) or LIMIT_BANNER_RE.search(text):
            return SessionState(LIMITED, at=at, resets_at=quota_resets_at(rec), detail=both[:300], uuid=uuid)
        if status == 401 or err in ("authentication_failed", "auth") or AUTH_RE.search(both):
            return SessionState(AUTH, at=at, detail=both[:300], uuid=uuid)
        if status in (400, 413) or FATAL_RE.search(both):
            return SessionState(FATAL, at=at, detail=both[:300], uuid=uuid)
        return SessionState(TRANSIENT, at=at, detail=both[:300], uuid=uuid)
    if rec["message"].get("stop_reason") in FINAL_STOP_REASONS:
        return SessionState(ENDED, at=at, detail=text[-300:], uuid=uuid)
    return SessionState(ACTIVE, at=at, uuid=uuid)


def is_dialog(rec: Any) -> bool:
    return (isinstance(rec, dict) and rec.get("type") in ("user", "assistant") and not rec.get("isSidechain")
            and not rec.get("isMeta") and isinstance(rec.get("message"), dict))


def state_of_lines(lines: Iterable[Any]) -> SessionState:
    last = None
    for rec in lines or ():
        if is_dialog(rec):
            last = rec
    return classify_record(last) if last is not None else SessionState(EMPTY)


def read_tail(path: str, max_bytes: int = TAIL_BYTES) -> List[dict]:
    """JSON records of the file's tail (a line cut in half at the start is dropped); [] on error."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                fh.readline()
            raw = fh.read()
    except OSError:
        return []
    out = []
    for line in raw.split(b"\n"):                      # not str.splitlines: see the module docstring
        try:
            d = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(d, dict):
            out.append(d)
    return out


def read_tail_with(path: str, wanted: Callable[[dict], bool], max_bytes: int = TAIL_BYTES) -> List[dict]:
    """The records of the smallest tail (``max_bytes``, then ``TAIL_GROWTH`` times more, …) that holds
    a ``wanted`` one; the whole file's records when none does; [] on error."""
    while True:
        recs = read_tail(path, max_bytes)
        if any(wanted(r) for r in recs):
            return recs
        try:
            if os.path.getsize(path) <= max_bytes:
                return recs
        except OSError:
            return recs
        max_bytes *= TAIL_GROWTH


def session_state(path: Optional[str]) -> SessionState:
    return state_of_lines(read_tail_with(path, is_dialog)) if path else SessionState(EMPTY)


def find_session_file(session_id: str, config_dir: str) -> Optional[str]:
    """``<config_dir>/projects/*/<session_id>.jsonl`` (newest when several)."""
    if not session_id or not config_dir:
        return None
    hits = glob.glob(os.path.join(glob.escape(config_dir), "projects", "*", glob.escape(session_id) + ".jsonl"))
    hits.sort(key=lambda p: os.path.getmtime(p) if os.path.exists(p) else -1, reverse=True)
    return hits[0] if hits else None


def last_activity(session_file: str) -> float:
    """Newest mtime of the transcript and its sidecar directory (subagent transcripts); 0 = none."""
    latest = 0.0
    try:
        latest = os.path.getmtime(session_file)
    except OSError:
        pass
    side = session_file[:-len(".jsonl")] if session_file.endswith(".jsonl") else session_file
    for dp, _dn, files in os.walk(side):
        for f in files:
            try:
                latest = max(latest, os.path.getmtime(os.path.join(dp, f)))
            except OSError:
                continue
    return latest
