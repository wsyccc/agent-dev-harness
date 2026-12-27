"""Code-host seam: the PR questions the review loop asks.

The ``gh``-backed implementation is the ``github`` plugin (:mod:`harness.plugins.codehost.github`).

Keeping this an interface means the loop's tricky logic (when is a PR "clean", has the reviewer
seen the latest push, is the loop stalled) is tested against an in-memory fake, not a live API.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol, Tuple

FeedbackItem = Dict[str, Any]   # {kind: inline|review|comment, id, author, path?, line?, body}
Thread = Dict[str, Any]         # {isResolved, id, author, path, line, body}


class CodeHost(Protocol):
    self_login: str

    def collect_feedback(self, repo: str, pr: str, since_ts: float) -> List[FeedbackItem]: ...
    def review_state(self, repo: str, pr: str) -> Tuple[List[Thread], Optional[str]]: ...
    def latest_commit_ts(self, repo: str, pr: str) -> float: ...
    def latest_reviewer_ts(self, repo: str, pr: str) -> float: ...


class PullRequests(CodeHost, Protocol):
    """What the service needs on top: open a pull request, see what became of it, answer in it.
    There is deliberately no way to merge."""

    def create_pr(self, repo: str, *, branch: str, base: str, title: str, body: str) -> str:
        """The URL. Idempotent per branch: a second call returns the existing pull request."""

    def pr_state(self, repo: str, pr: str) -> str: ...       # OPEN | MERGED | CLOSED
    def comment(self, repo: str, pr: str, text: str) -> None: ...


def parse_ts(iso: Optional[str]) -> float:
    if not iso:
        return 0.0
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0
