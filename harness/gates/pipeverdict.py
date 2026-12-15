"""Does this pipeline swallow the exit code, so a failure gets reported as success? (pure)

``git push … 2>&1 | tail -40`` exits with ``tail``'s status — almost always 0. In the incidents that
motivated this gate the visible output literally contained ``! [remote rejected]`` and the agent
still reported "pushed successfully". The bug is not "the command failed"; it is **"the failure was
reported as success"**. Agent-typed one-off commands are only reachable from a pre-tool-use hook,
which is why this lives in a gate rather than in shell-script hygiene.

Three families, each defined by *where the verdict lives*:

============== ====================================== ============================================
family         heads                                  fires when
============== ====================================== ============================================
rc_only        ``git push``, ``npm run`` (+config)    the head is anywhere but the last stage
tail_verdict   ``pytest``, ``python -m pytest``,      the next and last stage is ``head`` (it cuts
               ``yarn``                               off the "N passed / M failed" line)
gates_next     ``git rebase/merge/cherry-pick/pull/   the pipeline is followed by ``&&`` / ``||``
               revert/am``                            or is an ``if`` / ``while`` condition — the
                                                      next step would run on a half-applied tree
============== ====================================== ============================================

The narrowing was tuned by replaying real command history, not guessed: blocking every pipeline
from those heads would have flagged a large share of ordinary commands (``pytest | tail`` alone is
the house idiom, and keeps the verdict line); the narrowed rules flag only a small fraction.

Allowed on purpose: ``… | grep -q pat`` (the pipeline *is* a yes/no question) and
``… | tee file`` (output stays on disk; does not exempt ``gates_next``). ``set -o pipefail`` anywhere
in the command disables the check. Lexing failure -> empty result (fail open).
"""
from __future__ import annotations

import os
from typing import List, Tuple

from . import shellsplit
from .gatebypass import git_subcommand, harness_push_args

#: Wrapper scripts whose exit code is their only verdict (a deployment's own push wrapper, say).
#: Empty here; a deployment that has such wrappers extends this set.
RC_ONLY_NAMES: frozenset = frozenset()
RC_ONLY_PAIRS = frozenset({("git", "push"), ("npm", "run")})
TAIL_VERDICT_NAMES = frozenset({"pytest", "yarn"})
TRUNCATING_SINKS = frozenset({"head"})
GATES_NEXT_GIT_SUBS = frozenset({"rebase", "merge", "cherry-pick", "pull", "revert", "am"})
_GATING_OPS = frozenset({"&&", "||"})
_COND_KEYWORDS = frozenset({"if", "elif", "while", "until"})
_PIPE_OPS = frozenset({"|", "|&"})
_PY = frozenset({"python", "python3"})
_NOT_A_VERDICT = frozenset({"--help", "-h", "--version", "-V"})


def has_pipefail(cmd: str) -> bool:
    try:
        segs = shellsplit.segments(cmd or "")
    except shellsplit.LexError:
        return False
    for seg in segs:
        _, toks = shellsplit.split_prefix(seg)
        if not toks or toks[0] != "set":
            continue
        rest = toks[1:]
        for i, t in enumerate(rest):
            if t.startswith("-") and not t.startswith("--") and t.endswith("o") \
                    and i + 1 < len(rest) and rest[i + 1] == "pipefail":
                return True
    return False


def _head_of(toks: List[str]) -> Tuple[str, str]:
    if not toks:
        return "", ""
    name = os.path.basename(toks[0])
    args = toks[1:]
    if any(a in _NOT_A_VERDICT for a in args):
        return "", ""
    if name in RC_ONLY_NAMES:
        return name, "rc_only"
    if name in TAIL_VERDICT_NAMES:
        return name, "tail_verdict"
    if harness_push_args(toks) is not None:
        return "python -m harness push", "rc_only"     # a push: its rc is the verdict
    if name in _PY:
        for i, t in enumerate(args):
            if t == "-m" and i + 1 < len(args) and args[i + 1] == "pytest":
                return "python -m pytest", "tail_verdict"
        return "", ""
    if name == "git":
        sub, _, _ = git_subcommand(toks)
        if ("git", sub) in RC_ONLY_PAIRS:
            return "git " + sub, "rc_only"
        if sub in GATES_NEXT_GIT_SUBS:
            return "git " + sub, "gates_next"
        return "", ""
    for a, b in RC_ONLY_PAIRS:
        if name == a and args and args[0] == b:
            return "%s %s" % (a, b), "rc_only"
    return "", ""


def _pipelines(cmd: str):
    """-> ``[(stages, gates_next), …]``; ``gates_next`` = the pipeline's rc decides whether the next
    command runs (followed by ``&&``/``||``, possibly after a closing ``)``, or is a condition)."""
    out, cur, prev_pipe, closing = [], [], False, False

    def cond(p):
        return bool(p and p[0] and p[0][0] in _COND_KEYWORDS)

    for kind, val in shellsplit.stream(cmd or ""):
        if kind == "seg":
            closing = False
            if prev_pipe and cur:
                cur.append(list(val))
            else:
                if cur:
                    out.append((cur, cond(cur)))
                cur = [list(val)]
            prev_pipe = False
            continue
        prev_pipe = val in _PIPE_OPS
        if prev_pipe:
            continue
        if cur:
            if val == ")":
                closing = True
                out.append((cur, cond(cur)))
            else:
                out.append((cur, cond(cur) or val in _GATING_OPS))
            cur = []
            continue
        if closing and out:
            if val == ")":
                continue
            if val in _GATING_OPS:
                out[-1] = (out[-1][0], True)
            closing = False
    if cur:
        out.append((cur, cond(cur)))
    return out


def _is_predicate_sink(toks: List[str]) -> bool:
    if not toks or os.path.basename(toks[0]) not in ("grep", "egrep", "fgrep", "rg"):
        return False
    return any(t in ("-q", "--quiet") or (t.startswith("-") and not t.startswith("--") and "q" in t[1:])
               for t in toks[1:])


def _is_tee_to_file(toks: List[str]) -> bool:
    if not toks or os.path.basename(toks[0]) != "tee":
        return False
    return any(not t.startswith("-") for t in shellsplit.strip_redirs(toks[1:]))


def swallowed_rc(cmd: str) -> List[dict]:
    if not cmd or not cmd.strip():
        return []
    try:
        if has_pipefail(cmd):
            return []
        found: List[dict] = []
        for pipe, gates_next in _pipelines(cmd):
            if len(pipe) < 2:
                continue
            _, last = shellsplit.split_prefix(pipe[-1])
            if _is_predicate_sink(last):
                continue
            tee = _is_tee_to_file(last)
            sink = os.path.basename(last[0]) if last else "?"
            for i, seg in enumerate(pipe[:-1]):
                _, toks = shellsplit.split_prefix(shellsplit.strip_redirs(seg))
                head, family = _head_of(toks)
                if not head:
                    continue
                if family == "gates_next" and not gates_next:
                    continue
                if family != "gates_next" and tee:
                    continue
                if family == "tail_verdict" and (sink not in TRUNCATING_SINKS or len(pipe) != 2):
                    # With a filter in between, the author *chose* which lines to see; dropping
                    # `| head` would lose exactly the same information, so the gate must not teach it.
                    continue
                found.append({"head": head, "family": family, "position": i + 1,
                              "of": len(pipe), "sink": sink})
        return found
    except shellsplit.LexError:
        return []


def describe(found: List[dict]) -> str:
    lines = []
    for h in found:
        if h["family"] == "gates_next":
            lines.append("  - `%s` feeds a pipeline whose exit code (from `%s`) decides whether the next "
                         "step runs: a conflict stops it half-way and the next step runs anyway."
                         % (h["head"], h["sink"]))
        elif h["family"] == "tail_verdict":
            lines.append("  - `%s | %s` cuts off the final pass/fail summary line, and the exit code "
                         "is `%s`'s: you cannot tell whether it passed." % (h["head"], h["sink"], h["sink"]))
        else:
            lines.append("  - `%s` is stage %d/%d; the exit code comes from `%s` (almost always 0), so a "
                         "failure would look like success." % (h["head"], h["position"], h["of"], h["sink"]))
    lines.append("Fix: redirect to a file and check `$?`, add `set -o pipefail`, or use `if cmd; then`.")
    return "\n".join(lines)
