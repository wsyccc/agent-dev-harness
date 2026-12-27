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
* the allowlist comes from the commit / index being judged, never from the working tree;
* git must show the scanner the objects ``git push`` sends: replace refs are ignored
  (``GIT_NO_REPLACE_OBJECTS``), a grafts file blocks, per-invocation config
  (``git -c …`` / ``GIT_CONFIG_PARAMETERS``) is not passed on, and commits are read with plumbing
  (``cat-file commit``, ``diff-tree``) that ``log.*`` / ``diff.*`` / ``i18n.*`` settings do not change;
* the commits judged are everything not reachable from what the destination says it has (for a new
  ref: its branches, asked at push time): remote-tracking refs are not trusted (they are local and
  can be moved);
* the pre-push ref list is split on ASCII spaces only, and a line that does not parse blocks.

The pushing user's own identity (``user.name`` / ``user.email`` from the config *files*, not from
``git -c``) is exempt from the built-in shapes in the identity lines, as exact whole values: it is
the identity they chose to publish (where no identity is configured, e.g. CI, the published
identity is a literal in the allowlist). Any other identity is judged; a private term blocks everywhere.

Git failures raise :class:`GitError` (callers block): an unreadable push is not a clean push.
"""
from __future__ import annotations

import codecs
import os
import re
import subprocess
from typing import FrozenSet, Iterator, List, Optional, Sequence, Tuple

from ..core import config as C
from .scan import ALLOW_FILE, Finding, Scanner, dedupe, mask, parse_allow

ZERO = "0" * 40


def is_zero(sha: str) -> bool:
    """The all-zero object id of either hash function (SHA-1: 40, SHA-256: 64 digits)."""
    return bool(sha) and set(sha) == {"0"}
#: Blobs above this are not scanned by the push gate -> the push is blocked (cannot judge).
MAX_BLOB = 50_000_000
_DIFF_OPTS = ("--no-color", "--no-ext-diff", "--no-textconv", "--text", "-U0")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class GitError(RuntimeError):
    pass


# Only variables that change what *the scanner* sees without changing what `git push` sends may be
# dropped. GIT_GRAFT_FILE is kept on purpose: push honours it, and check_history_view() sees it
# through `rev-parse --git-path info/grafts` and blocks.
_DROP_ENV = ("GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")


def git_env() -> dict:
    """The environment for every git call of the scanner (see the module docstring)."""
    return C.child_env(drop=_DROP_ENV, drop_prefixes=("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"),
                       set_={"GIT_NO_REPLACE_OBJECTS": "1", "GIT_TERMINAL_PROMPT": "0"})


LS_REMOTE_TIMEOUT_S = 60


def _run(repo: str, *args: str, inp: Optional[bytes] = None,
         timeout: Optional[float] = None) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "--no-replace-objects", "-c", "core.quotePath=false", *args], cwd=repo,
                          input=inp, capture_output=True, env=git_env(), timeout=timeout)


def _git(repo: str, *args: str, inp: Optional[bytes] = None) -> bytes:
    p = _run(repo, *args, inp=inp)
    if p.returncode != 0:
        raise GitError("git %s failed: %s" % (" ".join(args[:3]), p.stderr.decode("utf-8", "replace")[-300:]))
    return p.stdout


def _text(b: bytes) -> str:
    return b.decode("utf-8", "replace")


_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")


def parse_refs(text: str) -> List[Tuple[str, str, str, str]]:
    """git's pre-push stdin -> ``[(local_ref, local_sha, remote_ref, remote_sha)]`` (pure).

    Split on ASCII spaces only (a ref name may contain other Unicode whitespace); a non-empty line
    that is not four fields with two object ids raises :class:`ValueError` — a ref list the gate
    cannot read must block, not turn into "nothing to check"."""
    out = []
    for line in (text or "").split("\n"):
        if not line.strip(" \r\t"):
            continue
        parts = line.rstrip("\r").split(" ")
        if len(parts) != 4 or not (_SHA.fullmatch(parts[1]) and _SHA.fullmatch(parts[3])):
            raise ValueError("unreadable pre-push ref line (%d fields)" % len(parts))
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


def check_history_view(repo: str) -> None:
    """A grafts file rewrites parents for every git command -> the scan could walk a different
    history than the one pushed. Refuse rather than guess."""
    path = _text(_git(repo, "rev-parse", "--git-path", "info/grafts")).strip()
    if path and os.path.exists(path if os.path.isabs(path) else os.path.join(repo, path)):
        raise GitError("%s exists (grafts change which history git shows); remove it or convert it "
                       "with `git replace --convert-graft-file`" % path)


def published_heads(repo: str, url: str) -> List[str]:
    """Branch tips the push destination itself reports right now, as far as this repository has them.
    ``[]`` = it cannot be told, so nothing is left out of the scan.

    ``url`` is the address git hands the hook, not the remote's name (its fetch address may be another
    repository). git applies ``url.*.insteadOf`` to it once more, which could ask a private mirror what is
    public; if the address would change, the answer is not used."""
    if not url or url.startswith("-"):
        return []
    try:
        same = _run(repo, "ls-remote", "--get-url", url, timeout=LS_REMOTE_TIMEOUT_S)
        if same.returncode != 0 or _text(same.stdout).rstrip("\n") != url:
            return []
        p = _run(repo, "ls-remote", "--heads", url, timeout=LS_REMOTE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return []
    if p.returncode != 0:
        return []
    tips = {line.split("\t")[0] for line in _text(p.stdout).splitlines()}
    return sorted(t for t in tips if _SHA.fullmatch(t) and _run(repo, "cat-file", "-e", t + "^{commit}").returncode == 0)


def new_commits(repo: str, local_sha: str, remote_sha: str, url: str = "") -> List[str]:
    """Commits reachable from ``local_sha`` that are not reachable from ``remote_sha`` (oldest
    first). Remote-tracking refs are deliberately not used: they are local and can be stale or
    moved. For a new ref (``remote_sha`` all zeros) or a tip this repository does not have, the
    destination is asked what it already has (:func:`published_heads`); no answer = the whole history."""
    args = ["rev-list", "--reverse", local_sha]
    if remote_sha and not is_zero(remote_sha) and _run(repo, "cat-file", "-e", remote_sha + "^{commit}").returncode == 0:
        args += ["--not", remote_sha]
    else:
        published = published_heads(repo, url)
        args += ["--not", *published] if published else []
    return [s for s in _text(_git(repo, *args)).split() if s]


def own_identity(repo: str) -> FrozenSet[str]:
    """``user.name`` / ``user.email`` from the config files (exempt in identity lines only).
    :func:`git_env` drops ``git -c`` values, so a push cannot declare a foreign identity "own"."""
    out = set()
    for k in ("user.name", "user.email"):
        p = _run(repo, "config", "--get", k)
        v = _text(p.stdout).strip()
        if p.returncode == 0 and v:
            out.add(v)
    return frozenset(out)


_PERSON = re.compile(r"^(.*?) <([^>]*)>(.*)$", re.S)
_STAMP = re.compile(r"^ \d+ [+-]\d{4}$")


def read_commit(repo: str, sha: str) -> Tuple[List[str], List[str], List[str], str]:
    """``(parents, identity values, other header texts, message)`` from the raw commit object.

    Identity values are ``[author name, author email, committer name, committer email]``. Every
    other header except ``tree`` / ``parent`` (``encoding``, ``mergetag``, signatures, anything
    custom) is returned as text to scan. The message is decoded with its declared ``encoding``."""
    raw = _git(repo, "cat-file", "commit", sha)
    head, _, body = raw.partition(b"\n\n")
    parents: List[str] = []
    ident: List[str] = []
    other: List[str] = []
    encoding = "utf-8"
    key = ""
    for line in head.split(b"\n"):
        if line.startswith(b" ") and key:
            other.append(_text(line[1:]))
            continue
        k, _, v = line.partition(b" ")
        key = _text(k)
        val = _text(v)
        if key == "parent":
            parents.append(val.strip())
        elif key in ("author", "committer"):
            m = _PERSON.match(val)
            ident += [m.group(1), m.group(2)] if m else [val]
            if m and not _STAMP.match(m.group(3)):
                other.append(m.group(3))                # anything after "<email>" but the timestamp
        elif key == "encoding":
            encoding = val.strip()
            other.append(val)
        elif key != "tree":
            other.append(val)
    try:
        codecs.lookup(encoding)
        message = body.decode(encoding, "replace")
    except (LookupError, ValueError):
        message = _text(body)
    if encoding.lower().replace("-", "") not in ("utf8", "") and message != _text(body):
        message += "\n" + _text(body)                  # judge both readings
    return parents, ident, other, message


def _names(raw: bytes) -> List[str]:
    return [n for n in _text(raw).split("\0") if n]


def scan_commit(repo: str, sha: str, scanner: Scanner, *, exempt_identity: FrozenSet[str] = frozenset()) -> List[Finding]:
    short = sha[:10]
    parents, ident, other, message = read_commit(repo, sha)
    out = scanner.scan_text(message, "commit %s message" % short)
    out += scanner.scan_text("\n".join(ident), "commit %s identity" % short, exempt=exempt_identity)
    if other:
        out += scanner.scan_text("\n".join(other), "commit %s headers" % short)
    base = [parents[0], sha] if parents else ["--root", sha]          # first parent for merges
    names = _git(repo, "diff-tree", "-r", "-z", "--name-only", "--no-commit-id", "--diff-filter=ACR",
                 "--no-renames", *base)
    out += _scan_names(scanner, _names(names), "file name @ %s:" % short)
    diff = _text(_git(repo, "diff-tree", "-r", "-p", "--no-commit-id", "--no-renames", "--src-prefix=a/",
                      "--dst-prefix=b/", *_DIFF_OPTS, *base))
    out += _scan_diff(scanner, diff, " @ %s" % short)
    return out


def iter_blobs(repo: str, rev: str) -> Iterator[Tuple[str, Optional[str]]]:
    """``(path, text)`` for every blob in ``rev``'s tree (binary blobs decoded leniently, never
    skipped); ``text`` is None only for a blob larger than :data:`MAX_BLOB`. Submodule entries
    (gitlinks) are yielded with empty text: their path is published too."""
    listing = _git(repo, "ls-tree", "-r", "-z", "--full-tree", rev).split(b"\0")
    blobs: List[Tuple[str, str]] = []
    for ent in listing:
        if not ent:
            continue
        meta, _, path = ent.partition(b"\t")
        parts = meta.split()
        if len(parts) == 3 and parts[1] == b"blob":
            blobs.append((_text(path), _text(parts[2])))
        elif len(parts) == 3 and parts[1] == b"commit":
            yield _text(path), ""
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


def _allow_text(repo: str, rev: str) -> str:
    p = _run(repo, "cat-file", "blob", "%s:%s" % (rev, ALLOW_FILE))
    if p.returncode != 0:
        if _run(repo, "cat-file", "-e", "%s:%s" % (rev, ALLOW_FILE)).returncode == 0:
            raise GitError("cannot read %s at %s" % (ALLOW_FILE, rev))
        return ""
    return _text(p.stdout)


def allow_at(repo: str, rev: str) -> FrozenSet[str]:
    """The allowlist as committed at ``rev`` (``""`` = the index). Missing = empty; invalid raises."""
    return parse_allow(_allow_text(repo, rev))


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


def scan_push(repo: str, refs_text: str, scanner: Scanner, *, url: str = "") -> List[Finding]:
    """``scanner``'s allowlist is replaced, per ref, by the one committed in the pushed commit."""
    out: List[Finding] = []
    try:
        refs = parse_refs(refs_text)
    except ValueError as e:
        raise GitError(str(e)) from None
    check_history_view(repo)
    ident = own_identity(repo)
    for local_ref, local_sha, remote_ref, remote_sha in refs:
        if is_zero(local_sha):
            continue                                   # deletion: no content leaves
        commit = _text(_git(repo, "rev-parse", local_sha + "^{commit}")).strip()
        s = scanner.with_allow(allow_at(repo, commit))
        out += s.scan_text(remote_ref, "ref name", first_line=0)
        for _, body in _tag_chain(repo, local_sha):
            out += s.scan_text(body, "tag %s" % remote_ref)
        out += scan_tree(repo, commit, s)
        for sha in new_commits(repo, commit, remote_sha, url):
            out += scan_commit(repo, sha, s, exempt_identity=ident)
    return dedupe(out)


def scan_staged(repo: str, scanner: Scanner) -> List[Finding]:
    """``scanner``'s allowlist is replaced by the one in the index."""
    check_history_view(repo)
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
