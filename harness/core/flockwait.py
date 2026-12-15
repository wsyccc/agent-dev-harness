"""Wait for an ``fcntl.flock`` with a deadline — the only low-level implementation in the repo.

Three hand-rolled copies of this loop used to exist, with drifting back-off constants and one real
bug: a bare ``except OSError`` treated ``EBADF`` / ``ENOLCK`` (no lock daemon on NFS) as "the lock is
busy", spun for the whole timeout, and then printed a misleading "who holds the lock" message for a
lock nobody held.

Mechanism lives here; *policy* stays with callers: the timeout message, the exception type, and
whatever diagnostics run while waiting (``on_wait``). The uncontended path is free: the first
``LOCK_NB`` succeeds without sleeping or calling anything.
"""
from __future__ import annotations

import fcntl
import time
from typing import Callable, Optional

__all__ = ["LockTimeout", "acquire"]

FIRST_DELAY_S = 0.02
MAX_DELAY_S = 0.5


class LockTimeout(TimeoutError):
    pass


def acquire(fd: int, *, timeout: float, lock_path: str = "", error: type = LockTimeout,
            timeout_message: Optional[Callable[[float], str]] = None,
            on_wait: Optional[Callable[[float], None]] = None,
            first_delay: float = FIRST_DELAY_S, max_delay: float = MAX_DELAY_S) -> None:
    """Poll ``flock(LOCK_EX | LOCK_NB)`` until acquired or ``timeout`` seconds elapsed.

    ``timeout <= 0`` means *try once* (not "wait forever" — that is a caller policy).
    Only ``BlockingIOError`` (EAGAIN) is retried; every other ``OSError`` propagates.
    Exceptions raised by ``on_wait`` are swallowed: diagnostics must never break locking.
    """
    started = time.monotonic()
    deadline = started + timeout
    delay = first_delay
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            now = time.monotonic()
            waited = now - started
            if now >= deadline:
                msg = (timeout_message(waited) if timeout_message
                       else "timed out waiting for %s (%gs)" % (lock_path or "<lock>", timeout))
                raise error(msg)
            if on_wait is not None:
                try:
                    on_wait(waited)
                except Exception:  # noqa: BLE001
                    pass
            time.sleep(delay)
            delay = min(delay * 2, max_delay)
