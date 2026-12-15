"""IO for push holds (:mod:`harness.prepush.holds` holds the decisions).

    python -m harness hold add <rev> --reason "…" [--by NAME]
    python -m harness hold release <rev> --reason "…" [--by NAME]
    python -m harness hold list [--json]
    python -m harness hold log [<sha prefix>]

:func:`gate` is what ``prepush/run.py`` calls with git's ref lines.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import socket
import subprocess
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional

from ..leakguard import gitscan
from . import holds as H


def _git(repo: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "--no-replace-objects", *args], cwd=repo, capture_output=True, text=True,
                          errors="replace")


def common_dir(repo: str) -> str:
    p = _git(repo, "rev-parse", "--git-common-dir")
    if p.returncode != 0:
        raise RuntimeError("not a git repository: %s" % repo)
    d = p.stdout.strip()
    return d if os.path.isabs(d) else os.path.join(repo, d)


def read_ledger(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def append(path: str, rec: dict) -> None:
    with open(path, "a", encoding="utf-8") as f:           # one short line: O_APPEND is atomic
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def exists(repo: str):
    def f(sha: str) -> Optional[bool]:
        p = _git(repo, "rev-parse", "--verify", "--quiet", sha + "^{commit}")
        return True if p.returncode == 0 else False if p.returncode == 1 else None
    return f


def is_ancestor(repo: str):
    def f(a: str, b: str) -> Optional[bool]:
        if a == b:
            return True
        p = _git(repo, "merge-base", "--is-ancestor", a, b)
        return True if p.returncode == 0 else False if p.returncode == 1 else None
    return f


def first_parent_chain(repo: str, local_sha: str, remote_sha: str) -> List[str]:
    rng = local_sha if (not remote_sha or set(remote_sha) == {"0"}) else "%s..%s" % (remote_sha, local_sha)
    p = _git(repo, "rev-list", "--first-parent", "--reverse", "--max-count=500", rng)
    return p.stdout.split() if p.returncode == 0 else []


PATCH_ID_MAX_COMMITS = 2000


#: Diff options pinned for patch ids: a hold and the push that checks it may run under different
#: git configurations (``diff.noprefix``, ``diff.renames``, ``diff.algorithm``, textconv, a
#: ``-diff`` attribute, ``log.showRoot`` …), and every one of those changes the diff text and so
#: the patch id. ``core.quotePath`` is pinned through ``-c`` (:data:`PATCH_GIT_CONFIG`).
PATCH_DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--text", "--root", "--no-renames",
                   "--src-prefix=a/", "--dst-prefix=b/", "--diff-algorithm=myers", "--indent-heuristic",
                   "-U3", "--ignore-submodules=none")
PATCH_GIT_CONFIG = ("-c", "core.quotePath=true")


def _patch_id_lines(repo: str, rng: List[str]) -> Optional[Dict[str, str]]:
    """``{patch id: commit}`` of the non-merge commits of a rev-list range; None = git failed or the
    range has more than :data:`PATCH_ID_MAX_COMMITS` commits (a partial map would read as "the held
    change is not in the push" — cannot judge = block)."""
    cnt = _git(repo, "rev-list", "--count", "--no-merges", *rng)
    if cnt.returncode != 0 or not cnt.stdout.strip().isdigit() or int(cnt.stdout) > PATCH_ID_MAX_COMMITS:
        return None
    # bytes all the way: with --text a binary file's raw bytes are in the diff (not UTF-8)
    log = subprocess.run(["git", "--no-replace-objects", *PATCH_GIT_CONFIG, "log", "-p", "--no-merges",
                          *PATCH_DIFF_OPTS, "--format=commit %H", *rng], cwd=repo, capture_output=True)
    if log.returncode != 0:
        return None
    if not log.stdout.strip():
        return {}
    pid = subprocess.run(["git", "patch-id", "--stable"], cwd=repo, input=log.stdout, capture_output=True)
    if pid.returncode != 0:
        return None
    out: Dict[str, str] = {}
    for line in pid.stdout.decode("ascii", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2:
            out[parts[0]] = parts[1]
    return out


def patch_ids(repo: str):
    """The commits a ref update sends: ``remote..local``; for a new branch, ``local`` minus every
    remote-tracking ref (the same estimate git uses for what is new)."""
    def f(local_sha: str, remote_sha: str) -> Optional[Dict[str, str]]:
        if remote_sha and not gitscan.is_zero(remote_sha):
            if exists(repo)(remote_sha) is not True:
                rng = [local_sha, "--not", "--remotes"]
            else:
                rng = ["%s..%s" % (remote_sha, local_sha)]
        else:
            rng = [local_sha, "--not", "--remotes"]
        return _patch_id_lines(repo, rng)
    return f


def commit_patch_id(repo: str, sha: str) -> str:
    """The patch id of one commit; ``""`` for merges, empty commits, or when git fails.
    (``log --no-merges -1 <merge>`` would answer with an ancestor's patch, so merges are asked first.)"""
    parents = _git(repo, "rev-list", "--parents", "-n", "1", sha)
    if parents.returncode != 0 or not 1 <= len(parents.stdout.split()) <= 2:
        return ""                                    # a merge (3+ words) or unreadable; a root is fine
    ids = _patch_id_lines(repo, ["-1", sha])
    return next(iter(ids), "") if ids else ""


def gate(repo: str, refs_text: str, remote: str) -> int:
    """0 = no held commit leaves; 1 = blocked (held commit, unreadable ledger, cannot judge)."""
    try:
        path = H.ledger_path(common_dir(repo))
        records, bad = H.parse_ledger(read_ledger(path))
        if bad:
            sys.stderr.write("pre-push: push-hold ledger %s has unreadable line(s) %s -> blocked (a bad "
                             "line could be a hold; fix the file)\n" % (path, ", ".join(str(i) for i, _ in bad)))
            return 1
        active = H.active_holds(records)
        if not active:
            return 0
        refs = [r for r in gitscan.parse_refs(refs_text) if not gitscan.is_zero(r[1])]
        anc = is_ancestor(repo)
        for sha, rec in list(active.items()):
            if "patch_id" not in rec and exists(repo)(sha):  # a hold written before patch ids existed
                active[sha] = dict(rec, patch_id=commit_patch_id(repo, sha))
        result = H.decide(active, refs, exists=exists(repo), is_ancestor=anc, patch_ids=patch_ids(repo))
    except (OSError, ValueError, RuntimeError) as e:
        sys.stderr.write("pre-push: cannot check push holds (%s) -> blocked\n" % e)
        return 1
    for sha, rec in result["stale"]:
        sys.stderr.write("pre-push: hold on %s no longer matches a commit here (history rewritten?); "
                         "release it: python -m harness hold release %s --reason \"…\"\n" % (sha[:12], sha[:12]))
    if not result["blocked"] and not result["undecidable"]:
        return 0
    first = result["blocked"][0] if result["blocked"] else None
    tip, branch = None, ""
    if first:
        for local_ref, local_sha, remote_ref, remote_sha in refs:
            if local_ref == first[2]:
                cut = list(active) + list(result["rewritten"].values())
                tip = H.safe_push_tip(first_parent_chain(repo, local_sha, remote_sha), cut, anc)
                branch = remote_ref[len("refs/heads/"):] if remote_ref.startswith("refs/heads/") else remote_ref
                break
    sys.stderr.write(H.render_block(result, safe_tip=tip, remote=remote, branch=branch) + "\n")
    return 1


def _record(repo: str, op: str, rev: str, reason: str, by: str) -> int:
    if not H.reason_ok(reason):
        sys.stderr.write("hold %s: give a real reason (--reason, at least %d characters)\n" % (op, H.REASON_MIN_CHARS))
        return 2
    path = H.ledger_path(common_dir(repo))
    active = H.active_holds(H.parse_ledger(read_ledger(path))[0])
    p = _git(repo, "rev-parse", "--verify", "--quiet", rev + "^{commit}")
    sha = p.stdout.strip() if p.returncode == 0 else ""
    if op == H.OP_RELEASE and sha not in active:
        sha = H.resolve_held(rev, active) or ""          # the held commit may be gone (rewritten)
        if not sha:
            sys.stderr.write("hold release: %r is not held\n" % rev)
            return 1
    if not sha:
        sys.stderr.write("hold %s: %r is not a commit here\n" % (op, rev))
        return 2
    user = getpass.getuser()
    subject = _git(repo, "log", "-1", "--format=%s", sha).stdout.strip() or active.get(sha, {}).get("subject", "")
    patch_id = commit_patch_id(repo, sha) if op == H.OP_HOLD else ""
    if op == H.OP_HOLD and not patch_id:
        sys.stderr.write("hold add: %s has no patch id (merge or empty commit); the hold matches this sha "
                         "only, not a rewritten copy of it\n" % sha[:12])
    append(path, H.make_record(op, sha, reason=reason, by=by or user, user=user, host=socket.gethostname(),
                               pid=os.getpid(), ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                               subject=subject, patch_id=patch_id))
    print("%s %s (%s)" % ("held" if op == H.OP_HOLD else "released", sha[:12], subject))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="harness hold", description="push holds (see harness/prepush/holds.py)")
    ap.add_argument("--repo", default=".")
    sub = ap.add_subparsers(dest="op", required=True)
    for name in ("add", "release"):
        s = sub.add_parser(name)
        s.add_argument("rev")
        s.add_argument("--reason", required=True)
        s.add_argument("--by", default="")
    ls = sub.add_parser("list")
    ls.add_argument("--json", action="store_true")
    lg = sub.add_parser("log")
    lg.add_argument("sha", nargs="?", default="")
    a = ap.parse_args(argv)
    repo = a.repo
    if a.op in ("add", "release"):
        return _record(repo, H.OP_HOLD if a.op == "add" else H.OP_RELEASE, a.rev, a.reason, a.by)
    records, bad = H.parse_ledger(read_ledger(H.ledger_path(common_dir(repo))))
    for i, line in bad:
        sys.stderr.write("unreadable ledger line %d: %s\n" % (i, line))
    if a.op == "list":
        active = H.active_holds(records)
        if a.json:
            print(json.dumps(active, ensure_ascii=False, indent=2))
        for sha, rec in active.items():
            if not a.json:
                print("%s  %s  by %s: %s" % (sha[:12], rec.get("ts", "?"), rec.get("by"), rec.get("reason")))
        return 1 if bad else 0
    for rec in H.history(records, a.sha):
        print("%s %-7s %s  by %s (%s@%s): %s" % (rec.get("ts", "?"), rec["op"], rec["sha"][:12], rec.get("by"),
                                                rec.get("user"), rec.get("host"), rec.get("reason")))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
