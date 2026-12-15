"""``local_json`` tracker plugin: a file-backed :class:`~harness.core.tracker.IssueTracker` —
for demos, tests, and single-person setups (``HARNESS_TRACKER_FILE``).

Writes go through :mod:`harness.core.statestore` (flock + atomic publish), so a watcher and an agent can
update the same tracker file concurrently without tearing it. Writes are idempotent and read back.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import List, Optional

from ...core import statestore
from ...core.tracker import Issue

KINDS = ("bug", "feature")


class LocalJsonTracker:
    def __init__(self, path: str):
        self.path = path

    def _all(self) -> dict:
        return statestore.load_lenient(self.path).get("issues") or {}

    def create(self, title: str, body: str = "", kind: str = "feature") -> Issue:
        if kind not in KINDS:
            raise ValueError("kind must be one of %s" % (KINDS,))
        with statestore.locked(self.path):
            st = statestore.load_lenient(self.path)
            issues = st.setdefault("issues", {})
            number = str(int(st.get("next", 1)))
            issue = Issue(number=number, title=title, body=body, kind=kind)
            issues[number] = asdict(issue)
            st["next"] = int(number) + 1
            statestore.save(self.path, st)
        return issue

    def get(self, number: str) -> Optional[Issue]:
        d = self._all().get(str(number))
        return Issue(**d) if d else None

    def set_status(self, number: str, status: str) -> Issue:
        if self.get(number) is None:
            raise KeyError(number)
        statestore.merge(self.path, {"issues": {str(number): {"status": status}}})
        got = self.get(number)
        if got is None or got.status != status:  # read back: a write that cannot be verified is a failure
            raise RuntimeError("status write for #%s did not stick" % number)
        return got

    def comment(self, number: str, text: str) -> None:
        with statestore.locked(self.path):
            st = statestore.load_lenient(self.path)
            st["issues"][str(number)]["comments"].append(text)
            statestore.save(self.path, st)

    def list(self, status: Optional[str] = None) -> List[Issue]:
        out = [Issue(**d) for d in self._all().values()]
        return [i for i in out if status is None or i.status == status]
