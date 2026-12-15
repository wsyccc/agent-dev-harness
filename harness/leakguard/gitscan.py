"""What is about to leave the machine, read from git, fed to the scanner.

* :func:`scan_push` (pre-push): for every pushed ref — the remote ref name; every commit not yet on
  the remote (message, added lines, added / renamed file names); annotated tag messages; and the
  **full tree** of the pushed commit. The tree scan is what makes the gate total: content that was
  committed before the gate existed is judged too, not only the diff.
* :func:`scan_staged` (pre-commit): added lines and file names in the index.
* :func:`scan_message` (commit-msg): the message, without git's ``#`` comment lines.

Git failures raise :class:`GitError` (callers block): an unreadable push is not a clean push.
"""
from __future__ import annotations

import re
import subprocess
from typing import Iterator, List, Optional, Sequence, Tuple

from .scan import Finding, Scanner, dedupe, mask

ZERO = "0" * 40
MAX_BLOB = 2_000_000
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class GitError(RuntimeError):
    pass


def _git(repo: str, *args: str, inp: Optional[bytes] = None) -> bytes:
    p = subprocess.run(["git", *args], cwd=repo, input=inp, capture_output=True)
    if p.returncode != 0:
        raise GitError("git %s failed: %s" % (" ".join(args[:3]), p.stderr.decode("utf-8", "replace")[-300:]))
    return p.stdout


def _text(b: bytes) -> str:
    return b.decode("utf-8", "replace")


def parse_refs(text: str) -> List[Tuple[str, str, str, str]]:
    """git's pre-push stdin -> ``[(local_ref, local_sha, remote_ref, remote_sha)]`` (pure)."""
    out = []
    for line in (text or "").splitlines():
        parts = line.split()
        if len(parts) == 4:
            out.append((parts[0], parts[1], parts[2], parts[3]))
    return out


def added_lines(diff: str) -> Iterator[Tuple[str, int, str]]:
    """Unified diff (``-U0`` is enough) -> ``(path, new_line_no, text)`` for each added line (pure)."""
    path, n = "", 0
    for line in diff.splitlines():
        if line.startswith("+++ "):
            p = line[4:]
            path = "" if p == "/dev/null" else (p[2:] if p.startswith("b/") else p)
            continue
        if line.startswith("--- ") or line.startswith("diff --git") or line.startswith("index "):
            continue
        m = _HUNK.match(line)
        if m:
            n = int(m.group(1))
            continue
        if line.startswith("+") and path:
            yield path, n, line[1:]
            n += 1
        elif line.startswith(" "):
            n += 1


def _scan_diff(scanner: Scanner, diff: str, suffix: str) -> List[Finding]:
    out: List[Finding] = []
    for path, n, text in added_lines(diff):
        for rule, cat, val in scanner.scan_line(text):
            out.append(Finding("%s%s" % (path, suffix), n, rule, cat, mask(val)))
    return out


def _scan_names(scanner: Scanner, names: Sequence[str], where: str) -> List[Finding]:
    out: List[Finding] = []
    for name in names:
        out.extend(scanner.scan_text(name, "%s %s" % (where, name), first_line=0))
    return out


def new_commits(repo: str, local_sha: str, remote_sha: str, remote: str) -> List[str]:
    """Commits reachable from ``local_sha`` that the remote does not have yet (oldest first)."""
    args = ["rev-list", "--reverse", local_sha, "--not"]
    args.append("--remotes=%s" % remote if remote else "--remotes")
    if remote_sha and remote_sha != ZERO:
        if subprocess.run(["git", "cat-file", "-e", remote_sha + "^{commit}"], cwd=repo,
                          capture_output=True).returncode == 0:
            args.append(remote_sha)
    return [s for s in _text(_git(repo, *args)).split() if s]


def scan_commit(repo: str, sha: str, scanner: Scanner) -> List[Finding]:
    short = sha[:10]
    out = scanner.scan_text(_text(_git(repo, "log", "-1", "--format=%B", sha)), "commit %s message" % short)
    names = _text(_git(repo, "show", "--format=", "--name-only", "--diff-merges=first-parent", "--diff-filter=ACR",
                       "--no-renames", sha))
    out += _scan_names(scanner, [n for n in names.splitlines() if n], "file name @ %s:" % short)
    diff = _text(_git(repo, "show", "--format=", "--no-color", "--no-ext-diff", "-U0", "--diff-merges=first-parent", sha))
    out += _scan_diff(scanner, diff, " @ %s" % short)
    return out


def iter_blobs(repo: str, rev: str) -> Iterator[Tuple[str, Optional[str]]]:
    """``(path, text)`` for every blob in ``rev``'s tree; ``text`` is None for binary / oversized blobs."""
    listing = _git(repo, "ls-tree", "-r", "-z", "--full-tree", rev).split(b"\0")
    blobs: List[Tuple[str, str]] = []
    for ent in listing:
        if not ent:
            continue
        meta, _, path = ent.partition(b"\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == b"blob":
            blobs.append((_text(path), _text(parts[2])))
    if not blobs:
        return
    batch = _git(repo, "cat-file", "--batch", inp=("\n".join(s for _, s in blobs) + "\n").encode())
    pos = 0
    for path, _ in blobs:
        nl = batch.index(b"\n", pos)
        size = int(batch[pos:nl].split()[2])
        body = batch[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
        yield path, (None if size > MAX_BLOB or b"\0" in body[:8000] else _text(body))


def scan_tree(repo: str, rev: str, scanner: Scanner) -> List[Finding]:
    """Every text blob of ``rev``'s tree, plus every path in it."""
    out: List[Finding] = []
    for path, text in iter_blobs(repo, rev):
        out += scanner.scan_text(path, "path %s" % path, first_line=0)
        if text is not None:
            out += scanner.scan_text(text, path)
    return out


def scan_push(repo: str, refs_text: str, scanner: Scanner, *, remote: str = "") -> List[Finding]:
    out: List[Finding] = []
    for local_ref, local_sha, remote_ref, remote_sha in parse_refs(refs_text):
        if local_sha == ZERO:
            continue                                   # deletion: no content leaves
        out += scanner.scan_text(remote_ref, "ref name", first_line=0)
        if _text(_git(repo, "cat-file", "-t", local_sha)).strip() == "tag":
            out += scanner.scan_text(_text(_git(repo, "cat-file", "tag", local_sha)), "tag %s" % remote_ref)
        commit = _text(_git(repo, "rev-parse", local_sha + "^{commit}")).strip()
        out += scan_tree(repo, commit, scanner)
        for sha in new_commits(repo, commit, remote_sha, remote):
            out += scan_commit(repo, sha, scanner)
    return dedupe(out)


def scan_staged(repo: str, scanner: Scanner) -> List[Finding]:
    names = _text(_git(repo, "diff", "--cached", "--name-only", "--diff-filter=ACR", "--no-renames"))
    out = _scan_names(scanner, [n for n in names.splitlines() if n], "file name")
    diff = _text(_git(repo, "diff", "--cached", "--no-color", "--no-ext-diff", "-U0"))
    out += _scan_diff(scanner, diff, " (staged)")
    return dedupe(out)


def strip_comments(message: str) -> str:
    """Drop git's ``#`` comment lines and everything below a scissors line (pure)."""
    keep = []
    for line in (message or "").splitlines():
        if line.startswith("# ------------------------ >8 ------------------------"):
            break
        if line.startswith("#"):
            continue
        keep.append(line)
    return "\n".join(keep)


def scan_message(message: str, scanner: Scanner) -> List[Finding]:
    return scanner.scan_text(strip_comments(message), "commit message")
