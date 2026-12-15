"""Push holds: "do not push this commit yet" as a machine guarantee, not a promise.

The incident: in a work tree several agents share, the owner told agent A "commit, but do not push
this yet". A complied. A quarter of an hour later agent B ran ``git push`` for its own work — and
pushed the whole branch, A's held commit included. git said nothing; nothing could have: ``git
push`` sends a *branch*, not "my change". On a shared branch, "I will not push" protects nothing.

A hold makes "somebody else pushes my held commit" impossible to happen *silently*:

* ``python -m harness hold add <rev> --reason "…"`` appends a record to the ledger;
* the pre-push gate (``prepush/run.py``) refuses any push whose new commits contain a held commit,
  names who held it and why, and shows the two ways out: release the hold (with a reason, recorded
  under your name), or push only up to the commit before the earliest hold (:func:`safe_push_tip`);
* ``release`` appends a release record. Both need a real reason (:func:`reason_ok`).

The ledger lives at ``<git-common-dir>/harness-push-holds.jsonl``: outside the work tree (never
dirty, never committed by accident) and shared by every linked worktree of the repository (a hold
set in one worktree must stop a push from another). It is append-only — the last record per sha
decides whether it is held, and the history of who held and released what stays readable.

Anyone can hold, anyone can release, but a release is written down with a reason. This is a guard
against well-meaning agents taking the wrong road, not against an adversary (any process that can
push can also write the ledger).

Rewritten history: ``commit --amend``, ``rebase``, ``pull --rebase`` and ``cherry-pick`` carry the
held *change* under a new sha, which no ancestry test recognises. So a hold also records the
change's ``git patch-id --stable``, and the gate compares it with the patch ids of the commits the
push sends: the same change under another sha is blocked too, and the message names the new sha.
What still escapes: the held change squashed or edited together with other changes (its patch id
is gone) and merge commits (no patch id; such a hold is matched by sha only — ``hold add`` says so).

Failure direction: closed. A ledger line that does not parse might be a hold -> the push is
blocked until the line is fixed; a commit whose ancestry or patch ids cannot be computed ->
blocked. A held commit that no longer exists here and whose change is not in the push is reported
as stale (release it), not blocking.
"""
from __future__ import annotations

import json
import os
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

LEDGER_NAME = "harness-push-holds.jsonl"
OP_HOLD, OP_RELEASE = "hold", "release"
REASON_MIN_CHARS = 12
REASON_MIN_CJK = 4
PLACEHOLDER_REASONS = frozenset({"n/a", "na", "none", "no", "-", "reason", "todo", "tbd", "xxx", "x",
                                 "skip", "whatever", "test", "wip"})

IsAncestor = Callable[[str, str], Optional[bool]]   # (a, b) -> a is ancestor-or-equal of b; None = unknown


def ledger_path(git_common_dir: str) -> str:
    return os.path.join(git_common_dir, LEDGER_NAME)


def reason_ok(reason: str) -> bool:
    """Long enough to mean something, and not a placeholder word."""
    r = (reason or "").strip()
    if not r or r.lower() in PLACEHOLDER_REASONS:
        return False
    has_cjk = any("一" <= ch <= "鿿" for ch in r)
    return len(r) >= (REASON_MIN_CJK if has_cjk else REASON_MIN_CHARS)


def parse_ledger(text: str) -> Tuple[List[dict], List[Tuple[int, str]]]:
    """Ledger text -> ``(records, bad_lines)``. A bad line is never skipped silently: it could be a
    hold, so callers block on it."""
    records, bad = [], []
    for i, line in enumerate((text or "").splitlines(), 1):
        s = line.strip()
        if not s:
            continue
        try:
            rec = json.loads(s)
        except ValueError:
            bad.append((i, s[:120]))
            continue
        if (not isinstance(rec, dict) or rec.get("op") not in (OP_HOLD, OP_RELEASE)
                or not isinstance(rec.get("sha"), str) or not rec["sha"].strip()):
            bad.append((i, s[:120]))
            continue
        records.append(rec)
    return records, bad


def active_holds(records: Iterable[dict]) -> Dict[str, dict]:
    """``{sha: hold record}`` for every sha whose last record is a hold."""
    last: Dict[str, dict] = {}
    for rec in records:
        last[rec["sha"].strip()] = rec
    return {sha: rec for sha, rec in last.items() if rec.get("op") == OP_HOLD}


def history(records: Iterable[dict], sha_prefix: str = "") -> List[dict]:
    p = (sha_prefix or "").strip().lower()
    return [r for r in records if not p or r["sha"].lower().startswith(p)]


def make_record(op: str, sha: str, *, reason: str, by: str, user: str, host: str, pid: int, ts: str,
                subject: str = "", patch_id: str = "") -> dict:
    """``by`` is free text; ``user`` / ``host`` / ``pid`` are always recorded next to it.
    ``patch_id`` (holds only) recognises the change after a rewrite."""
    rec = {"op": op, "sha": sha, "ts": ts, "by": by, "user": user, "host": host, "pid": int(pid),
           "reason": (reason or "").strip()}
    if subject:
        rec["subject"] = subject
    if patch_id:
        rec["patch_id"] = patch_id
    return rec


def resolve_held(rev: str, holds: Dict[str, dict]) -> Optional[str]:
    """A full sha or a unique prefix (at least 7 characters) of an active hold, so a hold whose
    commit no longer exists here can still be released. None = no unique match."""
    r = (rev or "").strip().lower()
    if len(r) < 7:
        return None
    found = [sha for sha in holds if sha.lower().startswith(r)]
    return found[0] if len(found) == 1 else None


def _zero(sha: str) -> bool:
    s = (sha or "").strip()
    return bool(s) and set(s) == {"0"}


def carried(hold_sha: str, local_sha: str, remote_sha: str, is_ancestor: IsAncestor) -> Optional[bool]:
    """Does pushing ``remote_sha..local_sha`` send ``hold_sha`` *anew*? None = cannot tell.

    The question is the range, not "is it an ancestor of what is pushed": a ref whose remote side
    already contains the held commit sends nothing new. The exclusion is made only when that is
    certain (a real remote sha that has the commit); a new branch (all-zero remote sha) or an
    unknown answer keeps the blocking direction."""
    r = is_ancestor(hold_sha, local_sha)
    if r is None or not r:
        return r
    if remote_sha and not _zero(remote_sha) and is_ancestor(hold_sha, remote_sha) is True:
        return False
    return True


PatchIds = Callable[[str, str], Optional[Dict[str, str]]]   # (local, remote sha) -> {patch id: commit}


def _rewritten(rec: dict, refs, patch_ids: Optional[PatchIds], cache: dict):
    """``(local_ref, new_sha)`` when the held change travels under another sha; ``"unknown"`` when
    the patch ids of some pushed range cannot be computed; None = not in the push."""
    pid = (rec.get("patch_id") or "").strip()
    if not pid or patch_ids is None:
        return None
    unknown = False
    for local_ref, local_sha, _rref, remote_sha in refs:
        key = (local_sha, remote_sha)
        if key not in cache:
            cache[key] = patch_ids(local_sha, remote_sha)
        ids = cache[key]
        if ids is None:
            unknown = True
        elif pid in ids:
            return (local_ref, ids[pid])
    return "unknown" if unknown else None


def decide(holds: Dict[str, dict], refs: Sequence[Tuple[str, str, str, str]], *,
           exists: Callable[[str], Optional[bool]], is_ancestor: IsAncestor,
           patch_ids: Optional[PatchIds] = None) -> dict:
    """The one verdict. ``refs`` = git's pre-push lines ``(local_ref, local_sha, remote_ref,
    remote_sha)`` without deletions. ``exists(sha)`` -> is the commit in this repository (None =
    cannot tell). ``patch_ids(local, remote)`` -> ``{patch id: commit}`` of the commits that range
    sends (None = cannot compute); holds carrying a ``patch_id`` are also matched by it. Returns
    ``{"blocked": [(sha, rec, local_ref)], "stale": [(sha, rec)], "undecidable": [(sha, why)],
    "rewritten": {held sha: new sha}}``."""
    blocked, stale, undecidable, rewritten = [], [], [], {}
    cache: dict = {}
    for sha, rec in holds.items():
        ex = exists(sha)
        if ex is None:
            undecidable.append((sha, "cannot tell whether the commit exists in this repository"))
            continue
        hit, unknown = None, False
        if ex:
            for local_ref, local_sha, _rref, remote_sha in refs:
                c = carried(sha, local_sha, remote_sha, is_ancestor)
                if c is None:
                    unknown = True
                elif c:
                    hit = (sha, rec, local_ref)
                    break
        if hit:
            blocked.append(hit)
            continue
        rw = _rewritten(rec, refs, patch_ids, cache)
        if isinstance(rw, tuple):
            blocked.append((sha, rec, rw[0]))
            rewritten[sha] = rw[1]
        elif unknown or rw == "unknown":
            undecidable.append((sha, "cannot compute whether the pushed commits contain it"))
        elif not ex:
            stale.append((sha, rec))
    return {"blocked": blocked, "stale": stale, "undecidable": undecidable, "rewritten": rewritten}


def first_carrier(chain: Sequence[str], hold_sha: str, is_ancestor: IsAncestor) -> Optional[int]:
    """Index of the first commit of a first-parent ``chain`` (old -> new) that contains ``hold_sha``;
    ``len(chain)`` when none does; None = cannot tell. Monotone along the chain -> binary search."""
    lo, hi = 0, len(chain)
    while lo < hi:
        mid = (lo + hi) // 2
        r = is_ancestor(hold_sha, chain[mid])
        if r is None:
            return None
        if r:
            hi = mid
        else:
            lo = mid + 1
    return lo


def safe_push_tip(chain: Sequence[str], hold_shas: Iterable[str], is_ancestor: IsAncestor) -> Optional[str]:
    """The newest commit of ``chain`` that contains **no** active hold (all holds checked together —
    suggesting "the commit before hold X" when that commit is itself held would send the user in a
    circle). None = no such commit, or cannot tell."""
    if not chain:
        return None
    cut = len(chain)
    for h in hold_shas:
        idx = first_carrier(chain, h, is_ancestor)
        if idx is None:
            return None
        cut = min(cut, idx)
    return chain[cut - 1] if cut > 0 else None


def render_block(result: dict, *, safe_tip: Optional[str], remote: str, branch: str) -> str:
    lines = ["pre-push: this push contains held commit(s) -> blocked"]
    rewritten = result.get("rewritten") or {}
    for sha, rec, local_ref in result["blocked"]:
        lines.append("  - %s (in %s) held by %s at %s: %s" % (sha[:12], local_ref, rec.get("by") or rec.get("user"),
                                                             rec.get("ts", "?"), rec.get("reason", "")))
        if sha in rewritten:
            lines.append("    the same change is pushed as %s (history rewritten); release the old hold and, if"
                         " it still applies, hold %s" % (rewritten[sha][:12], rewritten[sha][:12]))
    for sha, why in result["undecidable"]:
        lines.append("  - %s: %s (cannot judge = do not push)" % (sha[:12], why))
    lines.append("Ways out:")
    lines.append("  1. the hold is no longer needed: `python -m harness hold release <sha> --reason \"…\"`"
                 " (recorded under your name);")
    if safe_tip:
        lines.append("  2. push only your earlier work: `git push %s %s:refs/heads/%s`"
                     % (remote or "origin", safe_tip[:12], branch or "<branch>"))
    else:
        lines.append("  2. (no earlier commit without a hold to push up to)")
    return "\n".join(lines)
