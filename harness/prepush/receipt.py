"""Test receipts: decide *how much* the pre-push gate must run, without ever running nothing.

Problem: the full suite takes minutes, and ``git push`` is a compare-and-swap whose window spans the
whole hook. With several agents pushing to the same branch, a long hook loses the race almost every
time; retrying just reopens the same window. That is starvation, not bad luck — and the classic
"fix" agents reach for is ``--no-verify``, which is forbidden.

Fix: change the *baseline* of the scope decision, not add a skip switch.

* After a full run, record a receipt ``(commit, tree, rc, host, time)``.
* On the next push of ``P``: find the newest **green, full** receipt ``R`` on this host whose commit
  is an ancestor of (or equal to) ``P``. If ``diff(R, P)`` only touches *cheap paths* (docs, etc.)
  run the narrow guard suite instead of the full one. Otherwise run everything.
* There is no branch where zero tests run: even ``R == P`` runs the guard suite.

Negative evidence wins (learned from a real incident): the same tree failed, then a *later*
ancestor receipt from another agent made the re-push look "covered" and it passed with the narrow
suite — the failure was never re-examined. So red runs are recorded too, and :func:`red_veto`
rejects a baseline unless it *covers* every red ancestor of ``P``:

    covered(X by R)  <=>  X is an ancestor-or-equal of R  AND  R's green run is not older than X's red run

The time half matters: without it an old green would "clear" a newer red on the same commit.
All functions here are pure; git queries are injected as callables.
"""
from __future__ import annotations

import json
import os
import socket
import time
from dataclasses import asdict, dataclass
from typing import Callable, Iterable, List, Optional, Sequence

from ..core import pathglob

FULL = "full"
GUARD = "guard"

IsAncestor = Callable[[str, str], bool]  # (older, newer) -> True if older is ancestor-or-equal


@dataclass(frozen=True)
class Receipt:
    sha: str
    rc: int
    scope: str
    host: str
    at: float

    @property
    def green(self) -> bool:
        return self.rc == 0


@dataclass(frozen=True)
class Decision:
    scope: str           # FULL | GUARD
    baseline: str        # sha of the receipt used, or "" for none
    reason: str


def load(path: str) -> List[Receipt]:
    out: List[Receipt] = []
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    d = json.loads(line)
                    out.append(Receipt(str(d["sha"]), int(d["rc"]), str(d["scope"]),
                                       str(d["host"]), float(d["at"])))
                except (ValueError, KeyError, TypeError):
                    continue  # one torn line must not void the whole ledger
    except FileNotFoundError:
        pass
    return out


def append(path: str, r: Receipt) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:  # one short line per write: O_APPEND is atomic
        f.write(json.dumps(asdict(r)) + "\n")


def new_receipt(sha: str, rc: int, scope: str, *, host: Optional[str] = None,
                now: Optional[float] = None) -> Receipt:
    return Receipt(sha, int(rc), scope, host or socket.gethostname(), time.time() if now is None else now)


def pick_baseline(target: str, receipts: Sequence[Receipt], is_ancestor: IsAncestor, *,
                  host: str) -> Optional[Receipt]:
    """Newest green full-suite receipt from this host whose commit is an ancestor of ``target``."""
    usable = [r for r in receipts
              if r.green and r.scope == FULL and r.host == host and is_ancestor(r.sha, target)]
    return max(usable, key=lambda r: r.at, default=None)


def red_veto(target: str, baseline: Receipt, receipts: Sequence[Receipt],
             is_ancestor: IsAncestor) -> Optional[Receipt]:
    """The first red receipt (any host, any scope) that ``baseline`` does not cover, else None."""
    for x in sorted((r for r in receipts if not r.green), key=lambda r: r.at, reverse=True):
        if not is_ancestor(x.sha, target):
            continue
        covered = is_ancestor(x.sha, baseline.sha) and baseline.at >= x.at
        if not covered:
            return x
    return None


def only_cheap(paths: Iterable[str], cheap_globs: Sequence[str]) -> bool:
    """Path globs (``harness.core.pathglob``: ``*`` stays inside one segment, ``**`` = segments)."""
    paths = list(paths)
    return bool(paths) and all(any(pathglob.match(p, g) for g in cheap_globs) for p in paths)


def decide(target: str, receipts: Sequence[Receipt], *, host: str, is_ancestor: IsAncestor,
           changed_since: Callable[[str, str], Optional[List[str]]],
           cheap_globs: Sequence[str]) -> Decision:
    """Pick the test scope for pushing ``target``. ``changed_since(base, target)`` returns the changed
    paths, or ``None`` when git cannot tell (-> full)."""
    base = pick_baseline(target, receipts, is_ancestor, host=host)
    if base is None:
        return Decision(FULL, "", "no green full-suite receipt for an ancestor of this commit")
    veto = red_veto(target, base, receipts, is_ancestor)
    if veto is not None:
        return Decision(FULL, "", "red run on %s (%s) is not covered by receipt %s"
                        % (veto.sha[:10], veto.scope, base.sha[:10]))
    if base.sha == target:
        return Decision(GUARD, base.sha, "this exact commit already passed the full suite")
    changed = changed_since(base.sha, target)
    if changed is None:
        return Decision(FULL, "", "cannot compute the diff from receipt %s" % base.sha[:10])
    if only_cheap(changed, cheap_globs):
        return Decision(GUARD, base.sha, "%d file(s) since green %s, all cheap paths"
                        % (len(changed), base.sha[:10]))
    return Decision(FULL, "", "non-cheap changes since green %s" % base.sha[:10])
