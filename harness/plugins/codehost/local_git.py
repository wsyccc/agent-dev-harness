"""``local`` code-host plugin: pull requests as rows of a JSON file, for a setup without GitHub.

A branch counts as merged when the remote's base branch contains it, whoever merged it and however
(merge, fast-forward or rebase; a squash of several commits cannot be recognised — close it with
``python -m harness pr merged <n>``). Feedback comes from ``python -m harness pr comment <n> <text>``.
Good for trying the harness, for tests, and for one person on one machine.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import List, Optional, Tuple

from ...core import statestore
from ...prepush import landed
from ...review.codehost import FeedbackItem, Thread, parse_ts

OPEN, MERGED, CLOSED = "OPEN", "MERGED", "CLOSED"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class LocalPullRequests:
    self_login = "harness"

    def __init__(self, path: str, checkout: str = ""):
        self.path, self.checkout = path, checkout

    def all(self) -> dict:
        return statestore.load_lenient(self.path).get("prs") or {}

    def _get(self, pr: str) -> dict:
        got = self.all().get(str(pr).rsplit("/", 1)[-1])
        if got is None:
            raise KeyError("no pull request %s" % pr)
        return got

    def _put(self, row: dict) -> None:
        statestore.merge(self.path, {"prs": {row["number"]: row}})

    def create_pr(self, repo: str, *, branch: str, base: str, title: str, body: str) -> str:
        with statestore.locked(self.path):
            st = statestore.load_lenient(self.path)
            prs = st.setdefault("prs", {})
            for row in prs.values():
                if row["branch"] == branch:
                    return "local/%s" % row["number"]
            number = str(len(prs) + 1)
            prs[number] = {"number": number, "repo": repo, "branch": branch, "base": base, "title": title,
                           "body": body, "state": OPEN, "comments": []}
            statestore.save(self.path, st)
        return "local/%s" % number

    def pr_state(self, repo: str, pr: str) -> str:
        row = self._get(pr)
        if row["state"] == OPEN and self.checkout:
            tip = "refs/remotes/origin/" + row["branch"]
            got = landed.check(self.checkout, [tip], branch=row["base"])[0]
            if got.state in (landed.LANDED, landed.REWRITTEN):
                self.set_state(pr, MERGED)
                return MERGED
        return row["state"]

    def set_state(self, pr: str, state: str) -> None:
        self._put(dict(self._get(pr), state=state))

    def comment(self, repo: str, pr: str, text: str, author: Optional[str] = None) -> None:
        number = self._get(pr)["number"]
        with statestore.locked(self.path):
            st = statestore.load_lenient(self.path)
            rows = st["prs"][number]["comments"]
            rows.append({"id": len(rows) + 1, "author": author or self.self_login, "body": text, "at": _now()})
            statestore.save(self.path, st)

    # ── the review questions (:class:`~harness.review.codehost.CodeHost`) ────────────────────────
    def _others(self, pr: str) -> List[dict]:
        return [c for c in self._get(pr)["comments"] if c["author"] != self.self_login]

    def collect_feedback(self, repo: str, pr: str, since_ts: float) -> List[FeedbackItem]:
        return [{"kind": "comment", "id": c["id"], "author": c["author"], "body": c["body"]}
                for c in self._others(pr) if parse_ts(c["at"]) > since_ts]

    def review_state(self, repo: str, pr: str) -> Tuple[List[Thread], Optional[str]]:
        return [], None

    def latest_commit_ts(self, repo: str, pr: str) -> float:
        rc, out = landed.git_in(self.checkout)("log", "-1", "--format=%ct", "refs/remotes/origin/" + self._get(pr)["branch"])
        return float(out) if rc == 0 and out.isdigit() else 0.0

    def latest_reviewer_ts(self, repo: str, pr: str) -> float:
        return max((parse_ts(c["at"]) for c in self._others(pr)), default=0.0)

