"""The tracker interface the pipeline depends on.

The original system talked to a commercial work-tracking SaaS through a deterministic CLI wrapper.
Everything the pipeline actually needs is these five verbs — so that is the whole interface, and
any tracker (GitHub Issues, Jira, Linear, a JSON file) can sit behind it.

Card ids are tracker issue numbers (see :mod:`harness.core.cardid`); child cards have no issue of their
own, so callers resolve them to the root with :func:`harness.core.cardid.tracker_status_target` before
writing status.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import List, Optional, Protocol


@dataclass
class Issue:
    number: str
    title: str
    body: str = ""
    kind: str = "feature"          # "bug" | "feature" — decides the branch prefix
    status: str = "open"
    comments: List[str] = field(default_factory=list)


class IssueTracker(Protocol):
    def create(self, title: str, body: str = "", kind: str = "feature") -> Issue: ...
    def get(self, number: str) -> Optional[Issue]: ...
    def set_status(self, number: str, status: str) -> Issue: ...
    def comment(self, number: str, text: str) -> None: ...
    def list(self, status: Optional[str] = None) -> List[Issue]: ...
