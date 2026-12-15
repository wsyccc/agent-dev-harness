"""The one place that *publishes* a file: same-directory tmp + ``os.replace``.

``open(path, "w")`` truncates first and writes in chunks; any other process reading the path in
between sees an empty or half-written file. The harness is full of "one process writes, another
polls the directory" files (review receipts read by a commit gate on every commit, request
envelopes picked up by a runner, report envelopes globbed by the watcher). A local stress test
(several reader threads polling a JSON file while it is rewritten in a loop) makes the difference
obvious: direct writes regularly produce torn reads, atomic publishing never does.

Rules for the temporary name (each one was learned the hard way):

1. **same directory** as the target — ``os.replace`` across filesystems raises ``EXDEV``;
2. **must not look like a real artifact** — readers ``glob("*.json")``; a ``x.tmp.json`` would be
   picked up half-written. Hence ``.<name>.<pid>-<thread>.tmp`` (leading dot also hides it from glob);
3. **pid + thread id** — two writers sharing one tmp name truncate each other and then publish the
   torn result. With private tmps the worst case is ordinary last-write-wins.

Errors are never swallowed: silently skipping a write leaves readers running on a stale file.
"""
from __future__ import annotations

import glob
import json
import os
import re
import threading
import time
from typing import Optional

__all__ = ["tmp_name_for", "write_bytes_atomic", "write_text_atomic", "write_json_atomic",
           "sweep_stale_pid_tmps"]


def tmp_name_for(path, *, pid: Optional[int] = None, tid: Optional[int] = None) -> str:
    p = os.fspath(path)
    d, name = os.path.split(p)
    pid = os.getpid() if pid is None else pid
    tid = threading.get_ident() if tid is None else tid
    return os.path.join(d, ".%s.%d-%d.tmp" % (name, pid, tid))


def _target_mode(p: str) -> Optional[int]:
    """Inherit the target's permission bits — ``os.replace`` would otherwise silently turn a 0600
    credentials file into 0644."""
    try:
        return os.stat(p).st_mode & 0o7777
    except OSError:
        return None


def write_bytes_atomic(path, data: bytes, *, fsync: bool = False, mode: Optional[int] = None) -> str:
    p = os.fspath(path)
    parent = os.path.dirname(p)
    if parent:
        os.makedirs(parent, exist_ok=True)
    want_mode = mode if mode is not None else _target_mode(p)
    tmp = tmp_name_for(p)
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            if fsync:
                f.flush()
                os.fsync(f.fileno())
        if want_mode is not None:
            os.chmod(tmp, want_mode)
        os.replace(tmp, p)  # the atomic publish point
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p


def write_text_atomic(path, text: str, *, encoding: str = "utf-8", fsync: bool = False,
                      mode: Optional[int] = None) -> str:
    return write_bytes_atomic(path, (text or "").encode(encoding), fsync=fsync, mode=mode)


def write_json_atomic(path, obj, *, indent: Optional[int] = 2, fsync: bool = False,
                      mode: Optional[int] = None) -> str:
    return write_text_atomic(path, json.dumps(obj, indent=indent, ensure_ascii=False),
                             fsync=fsync, mode=mode)


_PID_TMP = re.compile(r"\.\d+\.tmp")


def sweep_stale_pid_tmps(path, *, min_age_s: float, now: Optional[float] = None) -> list:
    """Remove ``<path>.<pid>.tmp`` leftovers of writers that were SIGKILLed mid-write. Never raises.

    Two conditions, both required (bias: rather leave litter than delete a live file):
    the name has *exactly* that shape, and the file is older than ``min_age_s``.
    "Is that pid still alive?" is deliberately **not** a criterion — pids get recycled.
    """
    p = os.fspath(path)
    now = time.time() if now is None else now
    removed: list = []
    try:
        cands = glob.glob(glob.escape(p) + ".*.tmp")
    except Exception:  # noqa: BLE001
        return removed
    for cand in cands:
        if not _PID_TMP.fullmatch(cand[len(p):]):
            continue
        try:
            if now - os.path.getmtime(cand) < min_age_s:
                continue
            os.remove(cand)
        except OSError:
            continue
        removed.append(cand)
    return removed
