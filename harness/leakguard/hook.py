"""Git-hook entry points for the leak gate (thin IO; verdicts in :mod:`.scan` / :mod:`.gitscan`).

    python -m harness.leakguard.hook pre-commit
    python -m harness.leakguard.hook commit-msg <message-file>

The pre-push side is :func:`gate_push`, called by :mod:`harness.prepush.run` before any test runs.
Every path blocks on doubt: missing denylist, unreadable allowlist, git failure -> exit 1 with the
reason. There is no environment variable that turns this off.
"""
from __future__ import annotations

import sys
from typing import Optional

from ..core import config as C
from . import denylist as D
from . import gitscan as G
from .scan import Scanner, render


def make_scanner(repo: str, *, cfg: Optional[C.Config] = None, builtin_only: bool = False) -> Scanner:
    """Built-in rules + the configured private denylist (no allowlist: the git scanners install the
    one committed in what they judge). Raises :class:`~.denylist.DenylistError` (callers block)."""
    terms = [] if builtin_only else D.load_configured(cfg or C.load())
    return Scanner(terms)


def _blocked(stage: str, why: str) -> int:
    sys.stderr.write("%s: leak gate cannot run (%s) -> blocked. Cannot judge = do not allow.\n" % (stage, why))
    return 1


def gate_push(repo: str, refs_text: str, remote: str = "") -> int:
    try:
        scanner = make_scanner(repo)
        found = G.scan_push(repo, refs_text, scanner, remote=remote)
    except (D.DenylistError, ValueError, G.GitError) as e:
        return _blocked("pre-push", str(e))
    if found:
        sys.stderr.write(render(found, header="pre-push: leak scan found %d item(s) in the pushed content "
                                              "-> push blocked" % len(found)) + "\n")
        return 1
    sys.stderr.write("pre-push: leak scan clean (%d private term(s) + built-in rules)\n" % len(scanner.terms))
    return 0


def _repo() -> str:
    try:
        return G._text(G._git(".", "rev-parse", "--show-toplevel")).strip()
    except G.GitError:
        return ""


def pre_commit() -> int:
    repo = _repo()
    if not repo:
        return _blocked("pre-commit", "cannot locate the repository")
    try:
        found = G.scan_staged(repo, make_scanner(repo))
    except (D.DenylistError, ValueError, G.GitError) as e:
        return _blocked("pre-commit", str(e))
    if found:
        sys.stderr.write(render(found, header="pre-commit: leak scan found %d item(s) in the staged changes "
                                              "-> commit blocked" % len(found)) + "\n")
        return 1
    return 0


def commit_msg(path: str) -> int:
    repo = _repo()
    if not repo:
        return _blocked("commit-msg", "cannot locate the repository")
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            msg = f.read()
        found = G.scan_message(msg, make_scanner(repo).with_allow(G.allow_at(repo, "")))
    except (OSError, D.DenylistError, ValueError, G.GitError) as e:
        return _blocked("commit-msg", str(e))
    if found:
        sys.stderr.write(render(found, header="commit-msg: leak scan found %d item(s) in the commit message "
                                              "-> commit blocked" % len(found)) + "\n")
        return 1
    return 0


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["pre-commit"]:
        return pre_commit()
    if args[:1] == ["commit-msg"] and len(args) == 2:
        return commit_msg(args[1])
    sys.stderr.write("usage: python -m harness.leakguard.hook pre-commit | commit-msg <file>\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
