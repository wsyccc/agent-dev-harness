"""Read gate: "before writing a file in this repo, this session must have read the guides in full".

An agent that edits code without reading the repo's rules re-learns every old lesson the hard way.
A sentence asking it to read them is skipped under time pressure, so the check is mechanical: a
``PreToolUse`` hook on Write/Edit asks :func:`decide`, which looks at the session transcript.

What counts as having read a document (:func:`read_in_transcript`):

* a ``Read`` tool call on that file with no ``offset`` / ``limit``, or ``offset <= 1`` and a
  ``limit`` that covers every line;
* a Bash command whose command word is a whole-file reader (``cat``, ``bat``, ``nl``, ``less``,
  ``more``, ``view``) with the file as an argument, and whose output is neither piped onward nor
  redirected. Merely *mentioning* the path does not count: ``grep x AGENTS.md``,
  ``head -5 AGENTS.md``, ``sed -i … AGENTS.md``, ``cat AGENTS.md | head`` and
  ``cat AGENTS.md > /dev/null`` did not read it.

Three rules that came from real misfires and must stay:

* **only real tool calls count** (``type == "tool_use"`` blocks). Never scan tool results or text:
  the deny message itself names the files, is fed back into the transcript, and would otherwise
  satisfy the gate after one denial;
* **a subagent reads its own transcript.** The hook payload's ``transcript_path`` is the *main*
  session's; a subagent's tool calls live in ``<session>/subagents/agent-<agent_id>.jsonl``. An
  ``agent_id`` containing a path separator or ``..`` is ignored;
* **a nested worktree** (another work tree inside this repo's directory) also accepts reads of its
  own copy of each document.

Failure direction: no transcript / any internal error -> allow (the hook logs a trace line). A
gate whose own bug locks every agent out is worse than one that misses a read. The repo decides
*which* documents a path needs (``wanted``); this module only checks that they were read.
"""
from __future__ import annotations

import json
import os
import re
from typing import Callable, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from . import shellsplit

WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit")
#: Command words that print a whole file. Do not add head / tail / sed / grep: they read part of it.
FULL_READERS = frozenset({"cat", "bat", "nl", "less", "more", "view"})


def resolve_transcript(data: dict) -> str:
    if not isinstance(data, dict):
        return ""
    tp = data.get("transcript_path") or ""
    if not isinstance(tp, str):
        return ""
    aid = data.get("agent_id") or data.get("agentId") or ""
    if aid and isinstance(aid, str) and not ({"/", "\\"} & set(aid)) and ".." not in aid and tp.endswith(".jsonl"):
        sub = os.path.join(tp[:-len(".jsonl")], "subagents", "agent-%s.jsonl" % aid)
        if os.path.isfile(sub):
            return sub
    return tp


def tool_uses(transcript_path: str, names: Optional[Sequence[str]] = None) -> Iterator[Tuple[str, dict]]:
    """``(tool name, input)`` for every tool call the session really made. Never raises."""
    if not transcript_path or not os.path.isfile(transcript_path):
        return
    want = None if names is None else set(names)
    try:
        with open(transcript_path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if '"tool_use"' not in line:
                    continue                                  # speed only; the type check below decides
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                content = (obj.get("message") or {}).get("content") if isinstance(obj, dict) else None
                if not isinstance(content, list):
                    continue
                for b in content:
                    if not isinstance(b, dict) or b.get("type") != "tool_use":
                        continue
                    name = b.get("name") or ""
                    if want is not None and name not in want:
                        continue
                    inp = b.get("input")
                    yield name, (inp if isinstance(inp, dict) else {})
    except OSError:
        return


def rel_in_repo(path: str, repo: str) -> Optional[str]:
    try:
        real, root = os.path.realpath(path), os.path.realpath(repo)
    except (OSError, ValueError):
        return None
    if not real.startswith(root + os.sep):
        return None
    return os.path.relpath(real, root).replace(os.sep, "/")


def nested_worktree_root(path: str, repo: str) -> Optional[str]:
    root = os.path.realpath(repo)
    d = os.path.dirname(os.path.realpath(path))
    while d and d != os.path.dirname(d):
        if d == root:
            return None
        if os.path.exists(os.path.join(d, ".git")):
            return d
        d = os.path.dirname(d)
    return None


def _line_count(path: str) -> Optional[int]:
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    return data.count(b"\n") + (0 if data.endswith(b"\n") or not data else 1)


def _int_or_none(v) -> Optional[int]:
    if v is None or v == "":
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return -1


def read_covers_file(inp: dict, path: str) -> bool:
    off, lim = _int_or_none(inp.get("offset")), _int_or_none(inp.get("limit"))
    if off is not None and not (0 <= off <= 1):
        return False
    if lim is None:
        return True
    n = _line_count(path)
    return n is not None and lim >= n


_STDOUT_REDIR = re.compile(r"^(?:1?>>?|&>>?|>\|)")


def bash_full_reads(cmd: str, cwd: str) -> Set[str]:
    """Realpaths a Bash command prints in full. A reader whose stdout is piped onward or redirected
    (``cat f | head``, ``cat f > /dev/null``) did not show the file. Lexing failure -> empty set."""
    out: Set[str] = set()
    try:
        items = shellsplit.stream(cmd or "")
    except shellsplit.LexError:
        return out
    for i, (kind, seg) in enumerate(items):
        if kind != "seg":
            continue
        nxt = items[i + 1][1] if i + 1 < len(items) else None
        _, toks = shellsplit.split_prefix(seg)
        if toks and toks[0] in ("cd", "pushd"):
            # follow the directory change; one we cannot know makes relative paths unresolvable
            dest = toks[1] if len(toks) > 1 else "~"
            if "$" in dest or "`" in dest or dest == "-" or dest.startswith("-"):
                cwd = ""
            else:
                dest = os.path.expanduser(dest)
                cwd = dest if os.path.isabs(dest) else (os.path.join(cwd, dest) if cwd else "")
            continue
        if nxt in ("|", "|&") or any(_STDOUT_REDIR.match(t) for t in seg):
            continue
        if not toks or os.path.basename(toks[0]) not in FULL_READERS:
            continue
        for t in shellsplit.strip_redirs(toks[1:]):
            if not t or t.startswith("-"):
                continue
            t = os.path.expanduser(t)
            p = t if os.path.isabs(t) else (os.path.join(cwd, t) if cwd else "")
            if p:
                out.add(os.path.realpath(p))
    return out


def read_in_transcript(transcript_path: str, doc: str, roots: Sequence[str], cwd: str = "") -> bool:
    accepted: Dict[str, str] = {}
    for r in roots:
        p = os.path.join(r, doc)
        accepted[os.path.realpath(p)] = p
    for name, inp in tool_uses(transcript_path, ("Read", "Bash")):
        if name == "Read":
            fp = str(inp.get("file_path") or "")
            real = os.path.realpath(fp) if fp else ""
            if real in accepted and read_covers_file(inp, real):
                return True
        else:
            cmd = str(inp.get("command") or "")
            if os.path.basename(doc) in cmd and bash_full_reads(cmd, cwd) & set(accepted):
                return True
    return False


def decide(data: dict, repo: str, wanted: Callable[[str], List[str]]) -> dict:
    """-> ``{"allow", "missing", "rel", "why"}``. ``wanted(rel)`` = repo-relative docs to read first."""
    out = {"allow": True, "missing": [], "rel": "", "why": ""}
    if not isinstance(data, dict) or (data.get("tool_name") or "") not in WRITE_TOOLS:
        out["why"] = "not-a-write"
        return out
    ti = data.get("tool_input") or {}
    fp = str(ti.get("file_path") or ti.get("notebook_path") or "")
    if not fp:
        out["why"] = "no-path"
        return out
    if not os.path.isabs(fp):
        fp = os.path.join(str(data.get("cwd") or repo), fp)
    rel = rel_in_repo(fp, repo)
    if rel is None:
        out["why"] = "outside-repo"
        return out
    roots = [repo]
    wt = nested_worktree_root(fp, repo)
    if wt:
        roots.append(wt)
        rel = os.path.relpath(os.path.realpath(fp), wt).replace(os.sep, "/")
    out["rel"] = rel
    want = [d for d in wanted(rel) if any(os.path.isfile(os.path.join(r, d)) for r in roots)]
    if not want:
        out["why"] = "nothing-required"
        return out
    tp = resolve_transcript(data)
    if not tp or not os.path.isfile(tp):
        out["why"] = "no-transcript"
        return out
    cwd = str(data.get("cwd") or "")
    missing = [d for d in want if not read_in_transcript(tp, d, roots, cwd)]
    if missing:
        out.update(allow=False, missing=missing)
    else:
        out["why"] = "read"
    return out


def deny_text(res: dict, repo: str, *, hint: str = "") -> str:
    lines = ["Must read %s before writing `%s`." % (" + ".join(res["missing"]), res["rel"]),
             "This session has not read these in full yet:"]
    lines += ["  - %s" % os.path.join(repo, d) for d in res["missing"]]
    lines.append("Read each with the Read tool (no offset / limit) or `cat <path>`, then write again.")
    if hint:
        lines.append(hint)
    return "\n".join(lines) + "\n"
