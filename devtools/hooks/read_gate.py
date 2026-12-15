#!/usr/bin/env python3
"""PreToolUse(Write|Edit|MultiEdit|NotebookEdit): read the guides before writing this repo's files.

Any file -> AGENTS.md; code (devtools/lib/kb.py ``is_code``) -> also REVIEW_GUIDE.md, docs/README.md and
the design doc of the area the path belongs to (``devtools/kb which <path>``). Logic:
harness/gates/readgate.py (generic) + devtools/lib/kb.py (this repo's routing). This file is IO only.
Exit 0 = allow, exit 2 + stderr = deny. Internal errors / no transcript -> allow with a trace line.
Repo root = three levels up from this file (devtools/hooks/x.py).
"""
import json
import os
import sys

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))


def main() -> int:
    try:
        data = json.loads(sys.stdin.read(4_000_000) or "{}")
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[read-gate] unreadable payload (%s) -> allow\n" % e)
        return 0
    try:
        sys.path.insert(0, _REPO)
        sys.path.insert(0, os.path.join(_REPO, "devtools", "lib"))
        import kb  # noqa: PLC0415
        from harness.gates import readgate  # noqa: PLC0415
        res = readgate.decide(data, _REPO, kb.required_docs)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write("[read-gate] internal error (%s: %s) -> allow\n" % (type(e).__name__, e))
        return 0
    if res.get("allow"):
        if res.get("why") == "no-transcript":
            sys.stderr.write("[read-gate] no transcript -> allow\n")
        return 0
    sys.stderr.write(readgate.deny_text(res, _REPO, hint="Which path needs what: devtools/kb which <path>. "
                                                         "AGENTS.md = navigation and hard rules; REVIEW_GUIDE.md = "
                                                         "rules and definition of done; docs/README.md = index."))
    return 2


if __name__ == "__main__":
    sys.exit(main())
