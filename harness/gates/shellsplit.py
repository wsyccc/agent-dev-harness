"""A small, conservative shell lexer for command gates (pure functions).

The gates only need to answer structural questions about a command line an agent is about to run:
*which simple commands does it contain, what separates them, which env assignments prefix them*.
This lexer handles quoting (``'…'``, ``"…"``, backslash escapes), the control operators
``; & && || | |& ( )`` and newlines, and keeps redirections such as ``2>&1`` / ``&>file`` inside the
word they belong to.

Here-docs raise :class:`LexError` (callers treat it as "cannot judge" and fail **open**). Not
understood, but not an error either: ``$( … )`` / backtick substitutions (the ``(`` / ``)`` split
them into separate segments, so the substituted text is not seen as an argument) and ``case``
syntax. ``{ …; }`` groups and reserved words are handled by :func:`split_prefix` peeling
:data:`KEYWORDS`. A gate that guesses wrong on exotic syntax is worse than one that admits it
cannot judge.
"""
from __future__ import annotations

import os
import re
from typing import List, Tuple

OPERATORS = ("&&", "||", "|&", ";;", "|", ";", "&", "(", ")", "\n")
_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
#: Wrappers that run the rest of the line as the real command -> their options that take a value
#: as the next word (an option not listed is taken as a flag; ``--opt=value`` is one word).
WRAPPER_VALUE_OPTS = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir"}),
    "command": frozenset(), "builtin": frozenset(), "nohup": frozenset(),
    "exec": frozenset({"-a"}),
    "time": frozenset({"-f", "--format", "-o", "--output"}),
    "nice": frozenset({"-n", "--adjustment"}),
    "sudo": frozenset({"-u", "--user", "-g", "--group", "-C", "--close-from", "-D", "--chdir", "-h", "--host",
                       "-p", "--prompt", "-r", "--role", "-t", "--type", "-U", "--other-user", "-T",
                       "--command-timeout"}),
    "timeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "gtimeout": frozenset({"-s", "--signal", "-k", "--kill-after"}),
    "doas": frozenset({"-u", "-C"}),
    "stdbuf": frozenset({"-i", "--input", "-o", "--output", "-e", "--error"}),
    "ionice": frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid", "-P", "--pgid", "-u", "--uid"}),
    "caffeinate": frozenset({"-t", "-w"}),
    "xargs": frozenset({"-I", "-L", "-n", "--max-args", "-P", "--max-procs", "-s", "--max-chars", "-d",
                        "--delimiter", "-E", "-a", "--arg-file"}),
}
WRAPPERS = frozenset(WRAPPER_VALUE_OPTS)
#: Positional words a wrapper takes before the command (``timeout 600 git push``).
WRAPPER_POSITIONALS = {"timeout": 1, "gtimeout": 1}
#: Reserved words that can open a simple command (``if git push …``, ``then HUSKY=0 git push``,
#: ``{ git push …; }``, ``! git commit …``): the command after them is what runs.
KEYWORDS = frozenset({"if", "then", "else", "elif", "do", "while", "until", "!", "{"})


class LexError(ValueError):
    pass


def stream(cmd: str) -> List[Tuple[str, object]]:
    """``cmd`` -> ``[("seg", [tokens…]) | ("op", "&&"), …]``. Raises :class:`LexError`."""
    out: List[Tuple[str, object]] = []
    toks: List[str] = []
    buf: List[str] = []
    has_word = False
    i, n = 0, len(cmd or "")
    s = cmd or ""

    def flush_word():
        nonlocal has_word
        if has_word:
            toks.append("".join(buf))
        buf.clear()
        has_word = False

    def flush_seg():
        flush_word()
        if toks:
            out.append(("seg", list(toks)))
            toks.clear()

    while i < n:
        c = s[i]
        if c == "\\":
            if i + 1 < n:
                if s[i + 1] != "\n":
                    buf.append(s[i + 1])
                    has_word = True
                i += 2
                continue
            raise LexError("dangling backslash")
        if c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                raise LexError("unterminated single quote")
            buf.append(s[i + 1:j])
            has_word = True
            i = j + 1
            continue
        if c == '"':
            j = i + 1
            while j < n and s[j] != '"':
                if s[j] == "\\" and j + 1 < n and s[j + 1] in '"\\$`':
                    buf.append(s[j + 1])
                    j += 2
                    continue
                buf.append(s[j])
                j += 1
            if j >= n:
                raise LexError("unterminated double quote")
            has_word = True
            i = j + 1
            continue
        if c == "#" and not has_word:
            j = s.find("\n", i)
            i = n if j < 0 else j
            continue
        if c in " \t":
            flush_word()
            i += 1
            continue
        # redirections that contain '&' stay inside the word: 2>&1, >&2, &>file, &>>file
        if c == "&" and i + 1 < n and s[i + 1] == ">":
            buf.append("&>")
            has_word = True
            i += 2
            continue
        if c == "&" and buf and buf[-1].endswith((">", "<")):
            buf.append("&")
            i += 1
            continue
        op = next((o for o in OPERATORS if s.startswith(o, i)), None)
        if op is not None:
            flush_seg()
            out.append(("op", op))
            i += len(op)
            continue
        if c == "<" and s.startswith("<<", i):
            raise LexError("here-documents are not supported")
        buf.append(c)
        has_word = True
        i += 1
    flush_seg()
    return out


def segments(cmd: str) -> List[List[str]]:
    return [v for k, v in stream(cmd) if k == "seg"]  # type: ignore[misc]


def split_prefix(toks: List[str]) -> Tuple[dict, List[str]]:
    """Peel leading reserved words (:data:`KEYWORDS`), ``NAME=value`` assignments and wrapper commands.

    ``HUSKY=0 env FOO=1 git push`` -> ``({"HUSKY": "0", "FOO": "1"}, ["git", "push"])``.
    """
    env: dict = {}
    rest = list(toks)
    while rest:
        t = rest[0]
        if t in KEYWORDS:
            rest.pop(0)
            continue
        if _ASSIGN.match(t):
            k, _, v = t.partition("=")
            env[k] = v
            rest.pop(0)
            continue
        name = os.path.basename(t)
        if name in WRAPPERS:
            rest.pop(0)
            values = WRAPPER_VALUE_OPTS[name]
            while rest and rest[0].startswith("-") and rest[0] != "--":
                opt = rest.pop(0)
                if opt.startswith("--"):
                    if name == "env" and opt.startswith("--split-string"):
                        val = opt.partition("=")[2] if "=" in opt else (rest.pop(0) if rest else "")
                        rest = val.split() + rest        # env --split-string='cmd args'
                    elif opt in values and rest:
                        rest.pop(0)                      # --signal KILL
                    continue
                if name == "nice" and re.fullmatch(r"-[0-9]+", opt):
                    continue                             # nice -5
                letters = opt[1:]
                for k, ch in enumerate(letters):         # getopt: the first letter that takes a value
                    if name == "env" and ch == "S":      # takes the rest of the word, else the next word
                        val = letters[k + 1:] or (rest.pop(0) if rest else "")
                        rest = val.split() + rest        # env -S 'cmd args': the string is the command
                        break
                    if "-" + ch in values:
                        if k == len(letters) - 1 and rest:
                            rest.pop(0)                  # -n 5, -iu dev, -0I {}  (-k10s, -uroot: attached)
                        break
            if rest and rest[0] == "--":
                rest.pop(0)
            for _ in range(WRAPPER_POSITIONALS.get(name, 0)):
                if rest:
                    rest.pop(0)                          # timeout's DURATION
            continue
        break
    return env, rest


def strip_redirs(toks: List[str]) -> List[str]:
    """Drop redirection words (``2>&1``, ``>file``, ``> file``)."""
    out: List[str] = []
    skip = False
    for t in toks:
        if skip:
            skip = False
            continue
        if re.fullmatch(r"[0-9]*(>>?|<|&>>?)", t):
            skip = True
            continue
        if re.match(r"[0-9]*(>>?|<|&>>?)", t):
            continue
        out.append(t)
    return out
