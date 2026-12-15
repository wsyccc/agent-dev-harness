"""Is this ``git push`` / ``git commit`` turning a hook off? (pure verdict function)

The house rule is absolute: **git hooks are never skipped**. A slow hook is a reason to make it
faster, a flaky hook a reason to fix the flake, a red hook a reason to fix the code.

Why a code gate and not a sentence in the agent prompt: every time one spelling was blocked, an
agent found the next one. ``--no-verify`` was forbidden in prose -> agents kept using it (replaying
real command history showed it recurring again and again). It got a gate -> an agent switched to an env
var that disables *one* check inside the hook, while honestly mentioning it in the PR body. The
letter of every rule was respected; the intent was not. So the gate checks *intent-shaped* families:

1. ``--no-verify`` on push/commit, and ``git commit -n``
   (but **not** ``git push -n`` — that is ``--dry-run``, a safe diagnostic, and blocking it is a lie);
2. env vars whose only purpose is disabling hooks or checks (``HUSKY=0``, ``SKIP=…`` for the
   pre-commit framework, ``LEFTHOOK=0`` …; extendable per repo);
3. pointing the hooks directory elsewhere for this invocation: ``git -c core.hooksPath=…``,
   ``--config-env=core.hooksPath=VAR``, ``GIT_CONFIG_PARAMETERS`` / ``GIT_CONFIG_KEY_<n>``;
4. pointing it elsewhere *persistently*: ``git config [set] core.hooksPath <dir>`` with a value
   that is not one of the repo's own hook directories (``allowed_hooks_paths``, default
   ``githooks``); ``--unset`` / ``unset`` of the key; removing or renaming the whole ``[core]``
   section; setting ``include.path`` / ``includeIf.<cond>.path`` (an included file can set the
   hooks path). Reading any of them is fine.

Families 1-3 only judge segments whose git sub-command is push/commit: ``HUSKY=0 npm test`` is fine.

Failure direction — *infrastructure fails open, judgement fails closed*:

* cannot lex the command -> allow (and the hook logs a trace line). Missing a bypass is bad;
  blocking an innocent commit in a repo where skipping hooks is forbidden is a deadlock;
* a value that cannot be known statically (``HUSKY=$X git push``) -> **block**. The variable has no
  reason to exist except to disable the gate; treating "unknown" as "fine" would make the rule
  trivially bypassable.

This is safe to be strict about because the trigger surface is tiny: the gate only fires when the
words that disable a check are literally on the command line, and the fix ("remove them") is always
available. There is deliberately **no** escape-hatch env var: an escape hatch becomes the default path.
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Mapping, Optional, Sequence

from . import shellsplit

GATED_VERBS = frozenset({"push", "commit"})
NEUTRAL_VALUES = frozenset({"", "0", "false", "no", "off"})
HOOKS_PATH_KEY = "core.hookspath"

#: name -> (disabling semantics, human description). "truthy": any non-neutral value disables;
#: "falsy": a neutral value disables (``HUSKY=0``).
DEFAULT_GATE_ENVS: Dict[str, tuple] = {
    "HUSKY": ("falsy", "all husky-managed git hooks"),
    "HUSKY_SKIP_HOOKS": ("truthy", "all husky-managed git hooks"),
    "SKIP": ("truthy", "the listed pre-commit framework hooks"),
    "PRE_COMMIT_ALLOW_NO_CONFIG": ("truthy", "the pre-commit framework config check"),
    "LEFTHOOK": ("falsy", "all lefthook-managed git hooks"),
}

#: git top-level options that consume the following token.
GIT_TOP_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                                "--super-prefix", "--config-env", "--exec-path"})


def env_disables(name: str, value: str, table: Mapping[str, tuple]) -> Optional[bool]:
    """True / False / None (= value not statically known)."""
    spec = table.get(name)
    if spec is None:
        if name == "GIT_CONFIG_PARAMETERS":
            if HOOKS_PATH_KEY in (value or "").lower():
                return True
            return None if "$" in (value or "") else False
        if name.startswith("GIT_CONFIG_KEY_"):
            return (value or "").strip("'\"").lower() == HOOKS_PATH_KEY
        return False
    v = (value or "").strip().strip("'\"")
    if "$" in v or "`" in v:
        return None
    low = v.lower()
    return (low in NEUTRAL_VALUES) if spec[0] == "falsy" else (low not in NEUTRAL_VALUES)


def git_subcommand(toks: List[str]) -> tuple:
    """``["git", "-C", "x", "-c", "k=v", "push", …]`` -> ``("push", top_opts, args)``."""
    if not toks or os.path.basename(toks[0]) != "git":
        return "", [], []
    i, top = 1, []
    while i < len(toks):
        t = toks[i]
        if t in GIT_TOP_VALUE_OPTS:
            top.extend(toks[i:i + 2])
            i += 2
            continue
        if t.startswith("-"):
            top.append(t)
            i += 1
            continue
        return t, top, toks[i + 1:]
    return "", top, []


def _hooks_path_in_top(top: List[str]) -> Optional[str]:
    for i, t in enumerate(top):
        val = None
        if t == "-c" and i + 1 < len(top):
            val = top[i + 1]
        elif t == "--config-env" and i + 1 < len(top):
            val = top[i + 1]
        elif t.startswith("--config-env="):
            val = t.split("=", 1)[1]
        if val is not None and val.lower().startswith(HOOKS_PATH_KEY + "="):
            return "%s %s" % (t, val) if not t.startswith("--config-env=") else t
    return None


_CONFIG_READS = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l", "get", "list"})
_CONFIG_UNSETS = frozenset({"--unset", "--unset-all", "unset"})
_CONFIG_SECTION_OPS = frozenset({"--remove-section", "--rename-section", "remove-section", "rename-section"})
_CONFIG_VALUE_OPTS = frozenset({"-f", "--file", "--blob", "--type", "--default", "--comment", "--value"})


def config_hooks_path(args: List[str], allowed: Sequence[str]) -> Optional[str]:
    """``git config …`` arguments -> the offending token when they redirect / remove core.hooksPath."""
    words, i = [], 0
    while i < len(args):
        a = args[i]
        if a in _CONFIG_VALUE_OPTS:
            i += 2
            continue
        words.append(a)
        i += 1
    if any(w in _CONFIG_READS for w in words):
        return None
    lows = [w.lower() for w in words]
    if any(w in _CONFIG_SECTION_OPS for w in lows) and "core" in lows:
        return "%s core" % next(w for w in words if w.lower() in _CONFIG_SECTION_OPS)
    inc = next((w for w in words if re.fullmatch(r"include(?:if\..*)?\.path", w, re.I)), None)
    if inc:
        return inc
    keys = [j for j, w in enumerate(words) if w.lower() == HOOKS_PATH_KEY]
    if not keys:
        return None
    if any(w in _CONFIG_READS for w in words):
        return None
    if any(w in _CONFIG_UNSETS for w in words):
        return "unset core.hooksPath"
    rest = [w for w in words[keys[0] + 1:] if not w.startswith("-")]
    if not rest:
        return None                                   # `git config core.hooksPath` = a read
    value = rest[0].strip("'\"").rstrip("/")
    return None if value in allowed else "core.hooksPath %s" % rest[0]


def hits(cmd: str, *, extra_envs: Optional[Mapping[str, tuple]] = None,
         allowed_hooks_paths: Sequence[str] = ("githooks",)) -> List[dict]:
    """Every hook-disabling construct on a push/commit segment of ``cmd``, plus persistent
    hooks-path changes on ``git config`` segments.

    Raises :class:`shellsplit.LexError` when the command cannot be lexed (callers fail open).
    """
    table = dict(DEFAULT_GATE_ENVS)
    table.update(extra_envs or {})
    exported: Dict[str, str] = {}
    out: List[dict] = []
    for seg in shellsplit.segments(cmd or ""):
        env, toks = shellsplit.split_prefix(seg)
        if toks and toks[0] == "export":
            for t in toks[1:]:
                if "=" in t:
                    k, _, v = t.partition("=")
                    exported[k] = v
            continue
        verb, top, args = git_subcommand(toks)
        if verb == "config":
            bad = config_hooks_path(args, allowed_hooks_paths)
            if bad:
                out.append({"kind": "hooks_path", "verb": verb, "token": bad,
                            "disables": "all git hooks (hooks path redirected or removed)"})
            continue
        if verb not in GATED_VERBS:
            continue
        for name, value in list(exported.items()) + list(env.items()):
            verdict = env_disables(name, value, table)
            if verdict is None or verdict:
                what = table.get(name, ("", "all git hooks (hooks path redirected)"))[1]
                out.append({"kind": "env", "verb": verb, "token": "%s=%s" % (name, value),
                            "disables": what, "uncertain": verdict is None})
        for a in args:
            if a == "--no-verify" or (verb == "commit" and a == "-n"):
                out.append({"kind": "no_verify", "verb": verb, "token": a,
                            "disables": "every %s hook" % ("pre-push" if verb == "push" else "pre-commit/commit-msg")})
        hp = _hooks_path_in_top(top)
        if hp:
            out.append({"kind": "hooks_path", "verb": verb, "token": hp,
                        "disables": "all git hooks (hooks path redirected)"})
    return out


def describe(found: List[dict]) -> str:
    lines = ["This command disables a git hook (%s). Hooks are never skipped here." %
             "/".join(sorted({h["verb"] for h in found}))]
    for h in found:
        extra = " (value not statically known - treated as disabling)" if h.get("uncertain") else ""
        lines.append("  - `%s` turns off %s%s" % (h["token"], h["disables"], extra))
    lines.append("Fix: remove it and let the hook run. If the hook fails, fix what it reports; "
                 "if it is slow, run it in the background with a longer timeout; if it is flaky, "
                 "find and fix the flake. If you truly cannot proceed, stop and ask the owner.")
    return "\n".join(lines)
