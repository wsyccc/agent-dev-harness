"""``service doctor``: would the service work here? Read-only; every problem comes with what to do."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from typing import Callable, List, NamedTuple, Tuple

from ..core import config as C
from ..core import plugins

OK, WARN, FAIL = "ok", "warn", "FAIL"
Run = Callable[..., Tuple[int, str]]


class Check(NamedTuple):
    level: str
    what: str
    detail: str = ""


def run_cmd(*argv: str) -> Tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL,
                           env=C.child_env(set_={"GIT_TERMINAL_PROMPT": "0"}))
    except (OSError, subprocess.SubprocessError) as e:
        return 127, type(e).__name__
    return p.returncode, (p.stdout + p.stderr).strip()


def permission_check(args: str) -> Check:
    """Pure: a headless agent has nobody to ask, so without a permission setting it can only read."""
    if any(x in args for x in ("--permission-mode", "--dangerously-skip-permissions", "--allowedTools",
                               "--allowed-tools", "--settings")):
        return Check(OK, "agent permissions", args)
    return Check(FAIL, "agent permissions", "HARNESS_DISPATCH_CLAUDE_ARGS grants nothing, so the agent cannot edit "
                 "files or commit. See docs/deploy.md, \"What the agent may do\".")


def checks(cfg: C.Config, run: Run = run_cmd) -> List[Check]:
    out = [Check(OK if sys.version_info >= (3, 10) else FAIL, "python", sys.version.split()[0])]
    if cfg.unknown:
        out.append(Check(WARN, "env file", "unknown keys (ignored): %s" % ", ".join(cfg.unknown)))
    repo, checkout, base = cfg.str("HARNESS_SERVICE_REPO"), cfg.path("HARNESS_SERVICE_CHECKOUT"), cfg.str("HARNESS_SERVICE_BASE")
    out.append(Check(OK, "repository", repo) if repo else Check(FAIL, "repository", "set HARNESS_SERVICE_REPO"))
    if not checkout or run("git", "-C", checkout, "rev-parse", "--git-dir")[0] != 0:
        out.append(Check(FAIL, "checkout", "HARNESS_SERVICE_CHECKOUT must be a clone of the repository"))
    else:
        rc, text = run("git", "-C", checkout, "ls-remote", "--exit-code", "origin", "refs/heads/" + base)
        out.append(Check(OK, "checkout", "origin has %s" % base) if rc == 0 else
                   Check(FAIL, "checkout", "cannot read %s from origin: %s" % (base, text[-200:] or "no such branch")))
        rc, text = run("git", "-C", checkout, "config", "user.email")
        out.append(Check(OK, "git identity", "set") if rc == 0 and text else
                   Check(FAIL, "git identity", "set user.name and user.email, or the agent cannot commit"))
    claude = cfg.str("HARNESS_CLAUDE_BIN")
    if not shutil.which(claude):
        out.append(Check(FAIL, "claude", "%s is not installed or not on PATH" % claude))
    else:
        rc, text = run(claude, "auth", "status")
        out.append(Check(OK, "claude", "logged in") if rc == 0 else
                   Check(WARN, "claude", "cannot confirm the login (`%s auth status` exited %d)" % (claude, rc)))
    out.append(permission_check(cfg.str("HARNESS_DISPATCH_CLAUDE_ARGS")))
    tracker = None
    for what, make in (("tracker", plugins.make_tracker), ("code host", plugins.make_codehost),
                       ("notifier", plugins.make_notifier)):
        try:
            obj = make(cfg)
            out.append(Check(OK, what, type(obj).__name__))
            tracker = obj if what == "tracker" else tracker
        except (LookupError, ValueError, TypeError) as e:
            out.append(Check(FAIL, what, str(e)))
    if "github" in (cfg.str("HARNESS_TRACKER").strip(), cfg.str("HARNESS_CODEHOST").strip()):
        rc, _ = run(cfg.str("HARNESS_GH_BIN"), "auth", "status")
        out.append(Check(OK, "gh", "logged in") if rc == 0 else Check(FAIL, "gh", "not installed or not logged in "
                                                                                 "(`gh auth login`)"))
    if hasattr(tracker, "missing_labels"):
        try:
            missing = tracker.missing_labels()
            out.append(Check(FAIL, "labels", "missing: %s (run `python -m harness service setup`)" % ", ".join(missing))
                       if missing else Check(OK, "labels", "all there"))
        except (RuntimeError, OSError, ValueError) as e:
            out.append(Check(FAIL, "labels", str(e)[-200:]))
    for name in ("HARNESS_SERVICE_DIR", "HARNESS_DISPATCH_DIR"):
        out.append(_writable(name, cfg.path(name)))
    return out


def _writable(name: str, path: str) -> Check:
    """Judged on the nearest existing directory; nothing is created."""
    p = os.path.abspath(path)
    while not os.path.exists(p):
        p = os.path.dirname(p)
    ok = os.path.isdir(p) and os.access(p, os.W_OK | os.X_OK)
    return Check(OK if ok else FAIL, name, path if ok else "%s is not writable" % p)


def render(found: List[Check]) -> str:
    return "\n".join("%-5s %-22s %s" % c for c in found)
