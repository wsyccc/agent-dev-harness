#!/usr/bin/env python3
"""PreToolUse(Bash): this repo's command gates, run on every Bash call an agent makes here.

  1. hook bypass: --no-verify, hook-disabling env vars, -c core.hooksPath=..., git config core.hooksPath
     (harness/gates/gatebypass.py; the allowed hooks directory is this repo's `githooks`). Setting the
     leak gate's own configuration inline on a commit / push (LEAK_GATE_ENVS) counts as disabling it:
     the real values live in the shell profile, never on the command line;
  2. swallowed exit codes: `git push ... | tail`, `pytest | head`, ... (harness/gates/pipeverdict.py);
  3. shared work tree: `git stash`, `git add -A` / `.`, `git commit -a` (harness/gates/sharedtree.py) -
     several agents may work in one checkout; commit your own paths only.
Exit 0 = allow, exit 2 + stderr = deny (all findings listed). Infrastructure fails open (unreadable
payload, a check that cannot import or lex -> that check allows, trace on stderr); a verdict blocks.
"""
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


LEAK_GATE_ENVS = {
    "HARNESS_LEAK_DENYLIST": ("truthy", "the private half of the leak gate (denylist redirected)"),
    "HARNESS_PRIVATE_DIR": ("truthy", "the private half of the leak gate (private dir redirected)"),
    "HARNESS_ENV_FILE": ("truthy", "the configuration the hooks read"),
    "GIT_CONFIG_GLOBAL": ("truthy", "the identity the leak gate treats as your own"),
    "GIT_CONFIG_SYSTEM": ("truthy", "the identity the leak gate treats as your own"),
    "GIT_GRAFT_FILE": ("truthy", "the history git shows (a grafts file blocks the leak gate anyway)"),
}


def _bypass(cmd: str) -> str:
    from harness.gates import gatebypass as G  # noqa: PLC0415
    found = G.hits(cmd, extra_envs=LEAK_GATE_ENVS, allowed_hooks_paths=("githooks",))
    return G.describe(found) if found else ""


def _pipes(cmd: str) -> str:
    if "|" not in cmd:
        return ""
    from harness.gates import pipeverdict as P  # noqa: PLC0415
    found = P.swallowed_rc(cmd)
    return "This pipeline hides the exit code you need:\n" + P.describe(found) if found else ""


def _shared(cmd: str) -> str:
    if "git" not in cmd:
        return ""
    from harness.gates import sharedtree as S  # noqa: PLC0415
    found = S.hits(cmd)
    return S.describe(found) if found else ""


CHECKS = (("gate-bypass", _bypass), ("pipe-verdict", _pipes), ("shared-tree", _shared))


def main() -> int:
    try:
        data = json.loads(sys.stdin.read(4_000_000) or "{}")
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[bash-gate] unreadable payload (%s) -> allow\n" % e)
        return 0
    if not isinstance(data, dict) or data.get("tool_name") != "Bash":
        return 0
    cmd = (data.get("tool_input") or {}).get("command") or ""
    if not isinstance(cmd, str) or not cmd.strip():
        return 0
    sys.path.insert(0, _REPO)
    denials = []
    for name, fn in CHECKS:
        try:
            msg = fn(cmd)
        except Exception as e:  # noqa: BLE001 - one broken check only disables itself
            sys.stderr.write("[bash-gate] %s: %s: %s -> this check allows\n" % (name, type(e).__name__, e))
            continue
        if msg:
            denials.append("[%s]\n%s" % (name, msg.rstrip("\n")))
    if not denials:
        return 0
    sys.stderr.write("\n\n".join(denials) + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
