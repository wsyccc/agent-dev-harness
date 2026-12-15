"""What is about to leave the machine, read from git, fed to the scanner.

* :func:`scan_push` (pre-push): for every pushed ref — the remote ref name; every commit not yet on
  the remote (message, author / committer identity, added lines, added / renamed file names); the
  message of every annotated tag in a (possibly nested) tag chain; and the **full tree** of the
  pushed commit. The tree scan is what makes the gate total: content that was committed before the
  gate existed is judged too, not only the diff.
* :func:`scan_staged` (pre-commit): added lines and file names in the index.
* :func:`scan_message` (commit-msg): the message, without git's ``#`` comment lines.

Things that would otherwise hide content, each handled on purpose:

* binary blobs and UTF-16 text are scanned, never skipped (diffs use ``--text``; NULs are
  stripped for a second pass); a blob too large to scan blocks (:data:`MAX_BLOB`);
* ``.gitattributes`` (``-diff``, ``binary``, textconv drivers) cannot hide added lines:
  ``--text --no-textconv --no-ext-diff`` on every diff;
* an added line that itself starts with ``++ `` is content, not a file header (:func:`added_lines`);
* non-ASCII file names are read unescaped (``core.quotePath=false``);
* the allowlist comes from the commit / index being judged, never from the working tree.

The pushing user's own configured identity (``user.name`` / ``user.email``) is exempt in the
identity line: it is the identity they chose to publish. Any other identity is judged.

Git failures raise :class:`GitError` (callers block): an unreadable push is not a clean push.
"""
from __future__ import annotations

import re
import subprocess
from typing import FrozenSet, Iterator, List, Optional, Sequence, Tuple

from .scan import ALLOW_FILE, Finding, Scanner, dedupe, mask, parse_allow

ZERO = "0" * 40
#: Blobs above this are not scanned by the push gate -> the push is blocked (cannot judge).
MAX_BLOB = 50_000_000
_DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--text", "-U0")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class GitError(RuntimeError):
    pass


def _git(repo: str, *args: str, inp: Optional[bytes] = None) -> bytes:
    p = subprocess.run(["git", "-c", "core.quotePath=false", *args], cwd=repo, input=inp, capture_output=True)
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
    """Unified diff (``-U0`` is enough) -> ``(path, new_line_no, text)`` for each added line (pure).

    ``---`` / ``+++`` are file headers only between ``diff --git`` and the first hunk; inside a hunk
    a line ``+++ x`` is the added content ``++ x``."""
    path, n, in_header = "", 0, False
    for line in diff.split("\n"):
        if line.startswith("diff --git ") or line.startswith("diff --cc ") or line.startswith("diff --combined "):
            in_header, path = True, ""
            continue
        if in_header:
            if line.startswith("+++ "):
                p = line[4:]
                path = "" if p == "/dev/null" else (p[2:] if p.startswith("b/") else p)
                continue
            m = _HUNK.match(line)
            if m:
                in_header, n = False, int(m.group(1))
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
            out.append(Finding(scanner.redact(path) + suffix, n, rule, cat, mask(val)))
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


def own_identity(repo: str) -> FrozenSet[str]:
    """The configured ``user.name`` / ``user.email`` (exempt in identity lines only)."""
    out = set()
    for k in ("user.name", "user.email"):
        p = subprocess.run(["git", "config", "--get", k], cwd=repo, capture_output=True, text=True)
        if p.returncode == 0 and p.stdout.strip():
            out.add(p.stdout.strip())
    return frozenset(out)


def _names(raw: bytes) -> List[str]:
    return [n for n in _text(raw).split("\0") if n]


def scan_commit(repo: str, sha: str, scanner: Scanner, *, exempt_identity: FrozenSet[str] = frozenset()) -> List[Finding]:
    short = sha[:10]
    out = scanner.scan_text(_text(_git(repo, "log", "-1", "--format=%B", sha)), "commit %s message" % short)
    ident = _text(_git(repo, "log", "-1", "--format=%an%n%ae%n%cn%n%ce", sha))
    out += scanner.scan_text(ident, "commit %s identity" % short, exempt=exempt_identity)
    names = _git(repo, "show", "-z", "--format=", "--name-only", "--diff-merges=first-parent", "--diff-filter=ACR",
                 "--no-renames", sha)
    out += _scan_names(scanner, _names(names), "file name @ %s:" % short)
    diff = _text(_git(repo, "show", "--format=", *_DIFF_OPTS, "--diff-merges=first-parent", sha))
    out += _scan_diff(scanner, diff, " @ %s" % short)
    return out


def iter_blobs(repo: str, rev: str) -> Iterator[Tuple[str, Optional[str]]]:
    """``(path, text)`` for every blob in ``rev``'s tree (binary blobs decoded leniently, never
    skipped); ``text`` is None only for a blob larger than :data:`MAX_BLOB`."""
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
        yield path, (None if size > MAX_BLOB else _text(body))


def scan_tree(repo: str, rev: str, scanner: Scanner) -> List[Finding]:
    """Every blob of ``rev``'s tree, plus every path in it. A blob too large to scan raises."""
    out: List[Finding] = []
    for path, text in iter_blobs(repo, rev):
        out += scanner.scan_text(path, "path %s" % path, first_line=0)
        if text is None:
            raise GitError("%s is larger than %d bytes and cannot be scanned; keep large files out of "
                           "this repository" % (scanner.redact(path), MAX_BLOB))
        out += scanner.scan_text(text, path)
    return out


def allow_at(repo: str, rev: str) -> FrozenSet[str]:
    """The allowlist as committed at ``rev`` (``":"`` = the index). Missing = empty; invalid raises."""
    p = subprocess.run(["git", "show", "%s:%s" % (rev, ALLOW_FILE)], cwd=repo, capture_output=True)
    if p.returncode != 0:
        exists = subprocess.run(["git", "cat-file", "-e", "%s:%s" % (rev, ALLOW_FILE)], cwd=repo,
                                capture_output=True).returncode == 0
        if exists:
            raise GitError("cannot read %s at %s" % (ALLOW_FILE, rev))
        return frozenset()
    return parse_allow(_text(p.stdout))


def _tag_chain(repo: str, sha: str) -> Iterator[Tuple[str, str]]:
    """``(tag object sha, tag text)`` for every annotated tag from ``sha`` down to a non-tag."""
    seen = set()
    while _text(_git(repo, "cat-file", "-t", sha)).strip() == "tag" and sha not in seen:
        seen.add(sha)
        body = _text(_git(repo, "cat-file", "tag", sha))
        yield sha, body
        first = body.split("\n", 1)[0]
        if not first.startswith("object "):
            raise GitError("unreadable tag object %s" % sha[:10])
        sha = first.split()[1]


def scan_push(repo: str, refs_text: str, scanner: Scanner, *, remote: str = "") -> List[Finding]:
    """``scanner``'s allowlist is replaced, per ref, by the one committed in the pushed commit."""
    out: List[Finding] = []
    ident = own_identity(repo)
    for local_ref, local_sha, remote_ref, remote_sha in parse_refs(refs_text):
        if local_sha == ZERO:
            continue                                   # deletion: no content leaves
        commit = _text(_git(repo, "rev-parse", local_sha + "^{commit}")).strip()
        s = scanner.with_allow(allow_at(repo, commit))
        out += s.scan_text(remote_ref, "ref name", first_line=0)
        for _, body in _tag_chain(repo, local_sha):
            out += s.scan_text(body, "tag %s" % remote_ref)
        out += scan_tree(repo, commit, s)
        for sha in new_commits(repo, commit, remote_sha, remote):
            out += scan_commit(repo, sha, s, exempt_identity=ident)
    return dedupe(out)


def scan_staged(repo: str, scanner: Scanner) -> List[Finding]:
    """``scanner``'s allowlist is replaced by the one in the index."""
    s = scanner.with_allow(allow_at(repo, ""))
    names = _git(repo, "diff", "--cached", "-z", "--name-only", "--diff-filter=ACR", "--no-renames")
    out = _scan_names(s, _names(names), "file name")
    diff = _text(_git(repo, "diff", "--cached", *_DIFF_OPTS))
    out += _scan_diff(s, diff, " (staged)")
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
