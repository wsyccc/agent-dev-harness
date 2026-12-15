"""Does this command take other people's work out of a shared work tree? (pure verdict function)

Several agents often work in one checkout (one main work tree, or one pod), each on its own files.
Two everyday git commands are harmless for a single developer and destructive there:

1. **``git stash``** (bare, ``push``, ``save``) moves *every* uncommitted change out of the work
   tree — including the files another agent is writing right now. Nothing is left in place: the
   other agent's next read shows old content and nothing tells it why. In the incident that
   created this gate an agent stashed another agent's work in progress; a sentence in the agent
   prompt forbade it, and prose did not stop it.
2. **sweeping staging**: ``git add -A`` / ``--all`` / ``-u`` / ``--update`` / ``--renormalize``
   (also as unique prefixes: ``--al``), ``git add .`` (and ``:/``, ``*``), ``git commit -a`` /
   ``--all`` (also bundled: ``-am``) and ``git commit .`` stage changes this agent did not make. The commit then carries someone else's unreviewed half-finished work under
   this agent's message — and a later push publishes it.

What stays allowed: ``git stash list|show`` (read-only), ``pop|apply`` (the *recovery* path —
blocking recovery is the worst kind of gate), ``drop|clear|create|store|branch`` (they do not touch
the work tree's uncommitted changes); ``git add <explicit paths>``; ``git commit`` without ``-a``.

Not covered (listed under "Known limits" in ``docs/design/gates.md``): commands that *discard*
uncommitted work rather than move it — ``git checkout -- .``, ``git restore .``, ``git reset
--hard``, ``git clean -f``.

Scope: everywhere the hook is installed. Install it in the projects whose work trees are shared
(project-level ``.claude/settings.json``), not globally for a single-developer checkout.

Failure direction: the same as the other command gates — a command that cannot be lexed raises
:class:`~harness.gates.shellsplit.LexError` and the hook allows with a trace line; a positive
verdict always blocks; there is no escape hatch.
"""
from __future__ import annotations

from typing import List

from . import gatebypass, shellsplit

#: ``git stash`` actions that take the work tree's changes away. Bare ``git stash`` = ``push``.
STASH_CREATE = frozenset({"", "push", "save"})
#: ``git stash push`` options that consume a value (the value is never the action).
_STASH_VALUE_OPTS = frozenset({"-m", "--message", "--pathspec-from-file"})
#: ``git add`` long flags that stage changes beyond the paths named (git also accepts any unique
#: prefix: ``--al``, ``--upd``). ``--renormalize`` implies ``-u``.
ADD_SWEEP_LONG = ("--all", "--update", "--no-ignore-removal", "--renormalize")
#: Pathspecs that mean "everything here".
ADD_SWEEP_PATHS = frozenset({".", "./", ":/", ":/.", "*", ":(top)"})
#: Short ``git commit`` flags that take a value: in a bundle, letters after one of them are the value.
_COMMIT_VALUE_SHORTS = frozenset("mFcCtS")
#: Of those, the ones whose value may also be the next word (``-S`` takes an attached value only).
_COMMIT_VALUE_NEXT_SHORTS = frozenset("mFcCt")
#: Long ``git commit`` options whose value may be the next word.
_COMMIT_VALUE_LONG = frozenset({"--message", "--file", "--author", "--date", "--template",
                                "--reuse-message", "--reedit-message", "--fixup", "--squash",
                                "--cleanup", "--trailer", "--pathspec-from-file"})


def _long_sweep(t: str) -> bool:
    name = t.split("=", 1)[0]
    return len(name) >= 3 and any(flag.startswith(name) for flag in ADD_SWEEP_LONG)


def stash_action(args: List[str]) -> str:
    """The sub-action after ``git stash`` (``push`` / ``list`` / ``pop`` …); ``""`` for the bare form.
    ``--`` starts paths (``git stash -- f`` is a bare push); ``-m <msg>`` never names the action."""
    i = 0
    while i < len(args):
        t = args[i]
        if t == "--":
            return ""
        if t in _STASH_VALUE_OPTS:
            i += 2
            continue
        if t.startswith("-"):
            i += 1
            continue
        return t
    return ""


def add_sweeps(args: List[str]) -> str:
    """The sweeping flag / pathspec of a ``git add`` call, else ``""``."""
    after_dd = False
    for t in args:
        if t == "--" and not after_dd:
            after_dd = True
            continue
        if not after_dd and ((t.startswith("--") and _long_sweep(t))
                             or (t.startswith("-") and not t.startswith("--")
                                 and ("A" in t[1:] or "u" in t[1:]))):
            return t
        if (after_dd or not t.startswith("-")) and t in ADD_SWEEP_PATHS:
            return t
    return ""


def commit_sweeps(args: List[str]) -> str:
    """``-a`` / ``--all`` (or ``a`` before any value-taking letter in a short bundle), or an
    "everything here" pathspec (``git commit .``, ``git commit -- :/``), else ``""``. Option values
    (``-m .``) are skipped, never read as a pathspec."""
    i, after_dd = 0, False
    while i < len(args):
        t = args[i]
        i += 1
        if after_dd or not t.startswith("-") or t == "-":
            if t in ADD_SWEEP_PATHS:
                return t
            continue
        if t == "--":
            after_dd = True
            continue
        if t.startswith("--"):
            if t == "--all":
                return t
            if "=" not in t and any(o.startswith(t) for o in _COMMIT_VALUE_LONG):
                i += 1                                     # its value is the next word (also abbreviated)
            continue
        for k, ch in enumerate(t[1:], 1):
            if ch == "a":
                return t
            if ch in _COMMIT_VALUE_SHORTS:
                if k == len(t) - 1 and ch in _COMMIT_VALUE_NEXT_SHORTS:
                    i += 1                                 # `-m msg`: the value is the next word
                break
    return ""


def hits(cmd: str, *, _depth: int = 0) -> List[dict]:
    """Every stash-create / sweeping-staging segment of ``cmd``.
    Raises :class:`shellsplit.LexError` when the command cannot be lexed (callers fail open)."""
    out: List[dict] = []
    for seg in shellsplit.segments(cmd or ""):
        _, toks = shellsplit.split_prefix(shellsplit.strip_redirs(seg))
        if not toks:
            continue
        inners = gatebypass.shell_c_commands(toks)
        inners += gatebypass.expand_positional(toks) if inners else []
        if not inners and toks[0] == "eval":
            inners = [" ".join(toks[1:])]
        if inners:
            if _depth < 3:
                lexed = 0
                for inner in inners:
                    try:
                        out.extend(hits(inner, _depth=_depth + 1))
                        lexed += 1
                    except shellsplit.LexError:
                        continue
                if not lexed:
                    raise shellsplit.LexError("no word of the -c call can be lexed")
            continue
        verb, _top, args = gatebypass.git_subcommand(toks)
        if verb == "stash":
            action = stash_action(args)
            if action in STASH_CREATE:
                out.append({"kind": "stash", "token": ("git stash " + action).strip(),
                            "why": "moves every uncommitted change out of the work tree, other agents' included"})
        elif verb == "add":
            tok = add_sweeps(args)
            if tok:
                out.append({"kind": "sweep", "token": "git add " + tok,
                            "why": "stages changes you did not make (name your paths)"})
        elif verb == "commit":
            tok = commit_sweeps(args)
            if tok:
                out.append({"kind": "sweep", "token": "git commit " + tok,
                            "why": "commits every modified tracked file, other agents' included"})
    return out


def describe(found: List[dict]) -> str:
    lines = ["This work tree may be shared with other agents; this command would take their work:"]
    for f in found:
        lines.append("  - `%s`: %s" % (f["token"], f["why"]))
    lines += [
        "Instead:",
        "  - stage and commit only your own files: `git add <path> …` then `git commit -F <message file>`;",
        "  - to set work aside, make a WIP commit on your own branch (and reset it later), or copy",
        "    the files elsewhere; `git stash list|show|pop|apply` stay allowed for recovery.",
    ]
    return "\n".join(lines)
