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
   ``--config-env=core.hooksPath=VAR``, ``GIT_CONFIG_PARAMETERS`` / ``GIT_CONFIG_KEY_<n>`` — and the
   same four spellings with ``include.path`` / ``includeIf.<cond>.path`` (an included file can set
   the hooks path);
4. pointing it elsewhere *persistently*: ``git config [set] core.hooksPath <dir>`` with a value
   that is not one of the repo's own hook directories (``allowed_hooks_paths``, default
   ``githooks``); ``--unset`` / ``unset`` of the key; removing or renaming the whole ``[core]``
   section; setting ``include.path`` / ``includeIf.<cond>.path`` (an included file can set the
   hooks path). Reading any of them is fine.

Families 1-3 judge segments whose git sub-command runs client-side hooks (push, commit, merge,
rebase, am) or may be an alias for one (a word that is not a known hook-free built-in);
``HUSKY=0 npm test`` and ``git log --no-verify`` are fine. ``--no-verify`` is recognised in its
abbreviations (``--no-verif``) and ``-n`` inside bundled commit flags (``-nm``). ``git send-pack``
pushes without hooks and always counts. Aliases are judged by their value — ``git config
alias.p '…'`` and ``git -c alias.p=… p`` — as the command they expand to.
Assignments that reach a later push/commit count too: ``export X=…``, ``declare -x`` / ``typeset -x``,
and a bare ``X=…;`` statement (it changes an already exported variable). ``sh|bash|zsh -c '…'`` and
``eval …`` are judged on their inner command.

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
import shlex
from typing import Dict, List, Mapping, Optional, Sequence

from . import shellsplit

GATED_VERBS = frozenset({"push", "commit", "merge", "rebase", "am"})
#: Pushes without running any hook at all.
HOOKLESS_VERBS = frozenset({"send-pack"})
#: Built-in sub-commands that run no client-side hook. Any other word may be an alias (``git p``
#: for ``git push``), so it is judged like a gated verb.
UNHOOKED_BUILTINS = frozenset("""
    add apply archive bisect blame branch bundle cat-file check-attr check-ignore checkout cherry clean
    clone config count-objects describe diff diff-files diff-index diff-tree fetch for-each-ref
    format-patch fsck gc grep hash-object help init log ls-files ls-remote ls-tree merge-base mv notes
    pull range-diff reflog remote replace reset restore rev-list rev-parse revert rm shortlog show
    show-ref sparse-checkout stash status submodule switch symbolic-ref tag update-index update-ref
    var verify-commit verify-tag version worktree cherry-pick maintenance
""".split())
_COMMIT_VALUE_SHORTS = frozenset("mFcCt")
NEUTRAL_VALUES = frozenset({"", "0", "false", "no", "off"})
HOOKS_PATH_KEY = "core.hookspath"
_INCLUDE_KEY = re.compile(r"include(?:if\..*)?\.path", re.I)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
_DECLARE = frozenset({"export", "declare", "typeset", "readonly", "local"})


def _redirecting_key(key: str) -> bool:
    """A config key whose value can change where hooks come from."""
    k = (key or "").strip().strip("'\"")
    return k.lower() == HOOKS_PATH_KEY or bool(_INCLUDE_KEY.fullmatch(k))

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
            low = (value or "").lower()
            if HOOKS_PATH_KEY in low or re.search(r"include(?:if\.[^=]*)?\.path", low):
                return True
            return None if "$" in (value or "") else False
        if name.startswith("GIT_CONFIG_KEY_"):
            v = (value or "").strip("'\"")
            return None if "$" in v else _redirecting_key(v)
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
        if val is not None and "=" in val and _redirecting_key(val.split("=", 1)[0]):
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
    # Reads: a dashed read option anywhere, or the `get` / `list` sub-command in first position (a
    # later `get` is a value: `git config core.hooksPath get` sets the path to "get").
    if any(w.startswith("-") and w in _CONFIG_READS for w in words) or (words and words[0] in ("get", "list")):
        return None
    lows = [w.lower() for w in words]
    if any(w in _CONFIG_SECTION_OPS for w in lows) and "core" in lows:
        return "%s core" % next(w for w in words if w.lower() in _CONFIG_SECTION_OPS)
    inc = next((w for w in words if _INCLUDE_KEY.fullmatch(w)), None)
    if inc:
        return inc
    keys = [j for j, w in enumerate(words) if w.lower() == HOOKS_PATH_KEY]
    if not keys:
        return None
    if any(w in _CONFIG_UNSETS for w in words if w.startswith("-")) or words[0] == "unset":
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
    return _hits(cmd, table, allowed_hooks_paths, {}, 0)


def _hits(cmd: str, table: Mapping[str, tuple], allowed_hooks_paths: Sequence[str],
          exported: Dict[str, str], depth: int) -> List[dict]:
    out: List[dict] = []
    for seg in shellsplit.segments(cmd or ""):
        env, toks = shellsplit.split_prefix(seg)
        if not toks:
            exported.update(env)                       # bare `X=…;` changes an exported X
            continue
        if toks[0] in _DECLARE:
            for t in toks[1:]:
                if "=" in t and not t.startswith("-"):
                    k, _, v = t.partition("=")
                    exported[k] = v
            continue
        inners = shell_c_commands(toks)
        inners += expand_positional(toks) if inners else []
        if not inners and toks[0] == "eval":
            inners = [" ".join(toks[1:])]
        if inners:
            if depth < 3:
                scoped = dict(exported)
                scoped.update(env)
                lexed = 0
                for inner in inners:
                    try:
                        out.extend(_hits(inner, table, allowed_hooks_paths, dict(scoped), depth + 1))
                        lexed += 1
                    except shellsplit.LexError:
                        continue           # maybe an unknown option's value; judge the others
                if not lexed:
                    raise shellsplit.LexError("no word of the -c call can be lexed")   # callers fail open
            continue
        verb, top, args = git_subcommand(toks)
        if not verb:
            wrapped = harness_push_args(toks)
            if wrapped is not None:                        # `python -m harness push …` runs `git push …`
                verb, top, args = "push", [], wrapped
        for tok, value in _alias_defs(verb, top, args):
            if value is None or _alias_hits(value, table, allowed_hooks_paths, depth):
                out.append({"kind": "alias", "verb": verb or "git", "token": tok,
                            "disables": "git hooks, through an alias that expands to a hook bypass"
                            + (" (value not statically known)" if value is None else "")})
        if verb == "config":
            bad = config_hooks_path(args, allowed_hooks_paths)
            if bad:
                out.append({"kind": "hooks_path", "verb": verb, "token": bad,
                            "disables": "all git hooks (hooks path redirected or removed)"})
            continue
        if verb in HOOKLESS_VERBS:
            out.append({"kind": "no_verify", "verb": verb, "token": "git " + verb,
                        "disables": "every pre-push hook (send-pack never runs hooks)"})
            continue
        if not verb or (verb not in GATED_VERBS and verb in UNHOOKED_BUILTINS):
            continue
        for name, value in list(exported.items()) + list(env.items()):
            verdict = env_disables(name, value, table)
            if verdict is None or verdict:
                what = table.get(name, ("", "all git hooks (hooks path redirected)"))[1]
                out.append({"kind": "env", "verb": verb, "token": "%s=%s" % (name, value),
                            "disables": what, "uncertain": verdict is None})
        for a in args:
            if _is_no_verify(verb, a):
                out.append({"kind": "no_verify", "verb": verb, "token": a,
                            "disables": "every %s hook" % ("pre-push" if verb == "push" else "pre-commit/commit-msg")})
        hp = _hooks_path_in_top(top)
        if hp:
            out.append({"kind": "hooks_path", "verb": verb, "token": hp,
                        "disables": "all git hooks (hooks path redirected)"})
    return out


_SHELL_VALUE_LONG = ("--rcfile", "--init-file")


def shell_c_commands(toks: List[str]) -> List[str]:
    """The words to judge as command strings of ``sh|bash|zsh … -c …``; ``[]`` when ``toks`` is not
    a shell with a ``c`` flag (alone or bundled: ``-c``, ``-lc``, ``-ec``).

    Every word that is not an option, and not the value of an option *known* to take one
    (``-o``/``+o``/``-O``/``+O`` — also inside a bundle such as ``-eo`` — ``--rcfile``,
    ``--init-file``), is judged: an option this list does not know (``zsh --emulate sh -c '…'``)
    then costs one harmless extra word (``sh``) instead of hiding the command. The positional
    arguments after the command string (``$0``, ``$1`` …) are judged too — a false positive there
    blocks, it never lets a bypass through."""
    if not toks or os.path.basename(toks[0]) not in _SHELLS:
        return []
    has_c, words, pending = False, [], 0
    for t in toks[1:]:
        if pending:
            pending -= 1
            continue
        if t == "--":
            continue
        if t.startswith("--"):
            if t in _SHELL_VALUE_LONG:
                pending = 1
            continue
        if len(t) > 1 and t[0] in "-+":
            letters = t[1:]
            has_c = has_c or (t[0] == "-" and "c" in letters)
            pending = sum(1 for ch in letters if ch in "oO")
            continue
        words.append(t)
    return words if has_c else []


_POSITIONAL_REF = re.compile(r'"\$(?:\{([@*0-9])\}|([@*0-9]))"|\$(?:\{([@*0-9])\}|([@*0-9]))')


def expand_positional(toks: List[str]) -> List[str]:
    """``bash -c 'git push "$@"' _ --no-verify``: each command-string candidate that uses its
    positional parameters (``$0`` … ``$9``, ``$@``, ``$*``), with the words that follow it in
    ``toks`` substituted (shell-quoted) — so the expansion is judged by the same rules as any
    command, and ``bash -c 'echo "$1"' _ -n`` stays an ``echo``. ``[]`` when there is none."""
    words = shell_c_commands(toks)
    out = []
    for w in dict.fromkeys(words):
        if not _POSITIONAL_REF.search(w):
            continue
        try:
            args = toks[len(toks) - toks[::-1].index(w):]          # the words after (the last) ``w``
        except ValueError:
            continue
        if not args:
            continue

        def repl(m, args=args):
            name = next(g for g in m.groups() if g is not None)
            if name == "*" and m.group(0).startswith('"'):
                return shlex.quote(" ".join(args[1:]))   # "$*" is one word
            if name in "@*":
                return " ".join(shlex.quote(a) for a in args[1:])
            k = int(name)
            return shlex.quote(args[k]) if k < len(args) else "''"
        out.append(_POSITIONAL_REF.sub(repl, w))
    return out


def shell_c_command(toks: List[str]) -> Optional[str]:
    """The first of :func:`shell_c_commands` (None when there is none)."""
    words = shell_c_commands(toks)
    return words[0] if words else None


_PY_VALUE_OPTS = frozenset({"-W", "-X", "--check-hash-based-pycs"})


def harness_push_args(toks: List[str]) -> Optional[List[str]]:
    """The ``git push`` arguments of ``python -m harness push …`` (that command passes them on to
    ``git push``, so it is judged like one); None when ``toks`` is not that command. Spellings:
    ``-m harness`` / ``-mharness`` / ``-m harness.__main__`` followed by ``push``, and
    ``-m harness.prepush.testfirst`` (also with interpreter options before ``-m``)."""
    if not toks or not re.match(r"^python[0-9.]*$", os.path.basename(toks[0])):
        return None
    i = 1
    while i < len(toks):
        t = toks[i]
        i += 1
        if t in _PY_VALUE_OPTS:
            i += 1
            continue
        if t == "-" or not t.startswith("-") or t.startswith("--"):
            if t.startswith("--") and t != "--":
                continue                               # --version, --check-hash-based-pycs=… (rare)
            return None                                # a script, stdin or `--`: not the module
        for k, ch in enumerate(t[1:], 2):              # a short bundle: -Bm, -Esm, -Wdefault
            if ch == "c":
                return None                            # -c: a program string, not the module
            if ch in "WX":
                if k == len(t):
                    i += 1                             # the value is the next word
                break                                  # else the rest of the word is the value
            if ch == "m":
                mod = t[k:] if k < len(t) else (toks[i] if i < len(toks) else "")
                rest = toks[i:] if k < len(t) else toks[i + 1:]
                return _harness_push_rest(mod, rest)
    return None


def _harness_push_rest(mod: str, rest: List[str]) -> Optional[List[str]]:
    if mod.endswith(".__main__"):
        mod = mod[:-len(".__main__")]
    if mod == "harness.prepush.testfirst":
        return rest
    if mod == "harness" and rest[:1] == ["push"]:
        return rest[1:]
    return None


_PARAM_PAIR = re.compile(r"'([^']*)'(?:='([^']*)')?")


def env_bypasses(environ: Mapping[str, str], *, extra_envs: Optional[Mapping[str, tuple]] = None,
                 allowed_hooks_paths: Sequence[str] = ("githooks",)) -> List[str]:
    """``NAME=value`` of each variable in ``environ`` that disables or redirects hooks of a push
    (the families 2 and 3 above, judged on a real environment). An empty value is unset for the
    tools that read it; a hooks path in ``allowed_hooks_paths`` redirects nothing."""
    table = dict(DEFAULT_GATE_ENVS)
    table.update(extra_envs or {})
    out = []
    for name in sorted(environ):
        value = environ[name]
        if name in table:
            if value != "" and env_disables(name, value, table):
                out.append("%s=%s" % (name, value))
        elif name == "GIT_CONFIG_PARAMETERS":
            for key, val in _PARAM_PAIR.findall(value or ""):
                if not val and "=" in key:
                    key, _, val = key.partition("=")     # the older form: 'core.hooksPath=/x'
                if _redirecting_key(key) and not (key.lower() == HOOKS_PATH_KEY
                                                  and val.rstrip("/") in allowed_hooks_paths):
                    out.append("%s=%s" % (name, value))
                    break
        elif name.startswith("GIT_CONFIG_KEY_") and _redirecting_key(value):
            val = environ.get("GIT_CONFIG_VALUE_" + name[len("GIT_CONFIG_KEY_"):], "")
            if not (value.strip().lower() == HOOKS_PATH_KEY and val.rstrip("/") in allowed_hooks_paths):
                out.append("%s=%s" % (name, value))
    return out


def is_no_verify(verb: str, a: str) -> bool:
    """Does argument ``a`` of ``git <verb>`` skip that verb's hooks (``--no-verify`` and its
    prefixes; ``-n`` inside a ``commit`` short-flag bundle)?"""
    return _is_no_verify(verb, a)


def _is_no_verify(verb: str, a: str) -> bool:
    if len(a) >= len("--no-v") and "--no-verify".startswith(a):
        return True                                    # git accepts unique option prefixes
    if verb == "commit" and len(a) > 1 and a[0] == "-" and a[1] != "-":
        for ch in a[1:]:                               # bundled short flags: -nm, -an
            if ch == "n":
                return True
            if ch in _COMMIT_VALUE_SHORTS or not ch.isalpha():
                return False                           # the rest is that flag's value
    return False


def _alias_defs(verb: str, top: List[str], args: List[str]) -> List[tuple]:
    """``(token, value)`` for each alias defined by this command (value None = not knowable)."""
    out = []
    for i, t in enumerate(top):
        val = None
        if t == "-c" and i + 1 < len(top):
            val = top[i + 1]
        elif t.startswith("--config-env="):
            k = t.split("=", 1)[1].split("=", 1)[0]
            if k.lower().startswith("alias."):
                out.append((t, None))
            continue
        elif t == "--config-env" and i + 1 < len(top):
            k = top[i + 1].split("=", 1)[0]
            if k.lower().startswith("alias."):
                out.append(("--config-env " + top[i + 1], None))
            continue
        if val and "=" in val and val.split("=", 1)[0].lower().startswith("alias."):
            out.append(("-c " + val, val.split("=", 1)[1]))
    if verb == "config":
        for j, w in enumerate(args[:-1]):               # the value may itself start with "-"
            if w.lower().startswith("alias.") and not any(r in args for r in _CONFIG_READS):
                out.append(("%s %s" % (w, args[j + 1]), args[j + 1]))
                break
    return out


def _alias_hits(value: str, table: Mapping[str, tuple], allowed: Sequence[str], depth: int) -> bool:
    if depth >= 3:
        return False
    v = value.strip()
    cmd = v[1:] if v.startswith("!") else "git " + v
    try:
        return bool(_hits(cmd, table, allowed, {}, depth + 1))
    except shellsplit.LexError:
        return True                                    # an alias we cannot read is not judged safe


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
