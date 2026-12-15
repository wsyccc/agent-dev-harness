"""The single read-merge-write path for JSON state files (pod ``state.json``, ``feature_state.json``).

Why it exists: at one point eight different writers (agents running ``jq``, ad-hoc Python, the
watcher's own save) rewrote the same ``state.json``, each keeping a prose list of "fields to
preserve". One of them replaced the whole file and silently dropped two config keys.

:func:`merge` cannot replace a whole file by construction — it only touches keys present in
``updates``:

* dicts merge recursively;
* lists whose dotted path is in ``append_keys`` are de-duplicated appends;
* everything else is overwritten.

Two read modes, on purpose:

* :func:`load_strict` raises on corrupt JSON — a corrupt pod state must surface, not look idle;
* :func:`load_lenient` returns ``{}`` for a *missing or empty* file, but still raises on corruption.

Writes hold an ``flock`` on ``<path>.lock`` with a bounded wait (``HARNESS_STATE_LOCK_TIMEOUT_S``); on timeout the error names the
holder (pid + argv from a best-effort ``.owner`` sidecar) instead of hanging silently.
"""
from __future__ import annotations

import json
import os
import sys
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Iterator, Optional

from . import atomicio, flockwait
from . import config as C

STALE_TMP_AGE_S = 3600.0


class LockTimeout(flockwait.LockTimeout):
    pass


def save(path: str, st: Dict[str, Any]) -> None:
    atomicio.write_json_atomic(path, st, fsync=True)
    atomicio.sweep_stale_pid_tmps(path, min_age_s=STALE_TMP_AGE_S)


def load_strict(path: str) -> Dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_lenient(path: str) -> Dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except FileNotFoundError:
        return {}
    if not raw.strip():
        return {}
    return json.loads(raw)


def _owner_path(lock_path: str) -> str:
    return lock_path + ".owner"


def _describe_owner(lock_path: str) -> str:
    try:
        with open(_owner_path(lock_path), encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        return "holder unknown"
    pid = info.get("pid")
    alive = True
    try:
        os.kill(int(pid), 0)
    except (OSError, TypeError, ValueError):
        alive = False
    held = time.time() - float(info.get("since") or time.time())
    note = "" if alive else " (that pid is gone; sidecar may be stale)"
    return "held by pid %s for %.0fs: %s%s" % (pid, held, " ".join(info.get("argv") or [])[:120], note)


@contextmanager
def locked(path: str, *, timeout: Optional[float] = None) -> Iterator[None]:
    """Exclusive lock for a read-modify-write of ``path``. Not re-entrant."""
    lock_path = path + ".lock"
    t = C.load().float("HARNESS_STATE_LOCK_TIMEOUT_S") if timeout is None else timeout   # before open: no fd leak
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        flockwait.acquire(fd, timeout=t, lock_path=lock_path, error=LockTimeout,
                          timeout_message=lambda w: "waited %.0fs for %s: %s"
                          % (w, lock_path, _describe_owner(lock_path)))
        try:  # advisory sidecar only — mutual exclusion is the flock itself
            atomicio.write_json_atomic(_owner_path(lock_path),
                                       {"pid": os.getpid(), "since": time.time(), "argv": sys.argv[:6]})
        except OSError:
            pass
        yield
    finally:
        try:
            os.unlink(_owner_path(lock_path))
        except OSError:
            pass
        os.close(fd)


def _merge_into(dst: Dict[str, Any], src: Dict[str, Any], append_keys: Iterable[str], prefix: str) -> None:
    for k, v in src.items():
        dotted = prefix + k
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            _merge_into(dst[k], v, append_keys, dotted + ".")
        elif dotted in append_keys and isinstance(v, list):
            cur = list(dst.get(k) or [])
            for item in v:
                if item not in cur:
                    cur.append(item)
            dst[k] = cur
        else:
            dst[k] = v


def merge(path: str, updates: Dict[str, Any], *, append_keys: Iterable[str] = (),
          create_ok: bool = False, timeout: Optional[float] = None) -> Dict[str, Any]:
    """Merge ``updates`` into the JSON file at ``path`` under lock; return the new state."""
    keys = frozenset(append_keys)
    with locked(path, timeout=timeout):
        if os.path.exists(path):
            st = load_strict(path)
        elif create_ok:
            st = {}
        else:
            raise FileNotFoundError(path)
        _merge_into(st, updates, keys, "")
        save(path, st)
        return st
