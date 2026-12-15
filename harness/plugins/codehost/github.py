"""``github`` code-host plugin: :class:`~harness.review.codehost.CodeHost` over the ``gh`` CLI.

REST (paginated) for comments, reviews and commits; one GraphQL query for review-thread resolution
state and ``reviewDecision``. Needs ``gh`` installed and authenticated (``HARNESS_GH_BIN``) and the
login the harness acts as (``HARNESS_CODEHOST_LOGIN``): its own comments are never feedback.
"""
from __future__ import annotations

import json
import subprocess
from typing import Any, List, Optional, Tuple

from ...review.codehost import FeedbackItem, Thread, parse_ts


class GitHubCLI:
    """Implementation over the ``gh`` CLI (REST + one GraphQL query for thread resolution state)."""

    def __init__(self, self_login: Optional[str], *, gh: str = "gh"):
        if not self_login:
            raise ValueError("the github plugin needs the login the harness acts as "
                             "(HARNESS_CODEHOST_LOGIN): without it, its own replies would count as feedback")
        self.self_login, self.gh = self_login, gh

    def _json(self, args: List[str]) -> Any:
        p = subprocess.run([self.gh, *args], capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError("gh %s failed: %s" % (" ".join(args[:3]), p.stderr[-300:]))
        return json.loads(p.stdout or "null")

    def _pages(self, endpoint: str) -> List[dict]:
        data = self._json(["api", "--paginate", "--slurp", endpoint]) or []
        return [x for page in data for x in (page or [])]

    def collect_feedback(self, repo: str, pr: str, since_ts: float) -> List[FeedbackItem]:
        out: List[FeedbackItem] = []
        for c in self._pages("repos/%s/pulls/%s/comments" % (repo, pr)):
            if (c.get("user") or {}).get("login") != self.self_login and parse_ts(c.get("created_at")) > since_ts:
                out.append({"kind": "inline", "id": c.get("id"), "author": c["user"]["login"],
                            "path": c.get("path"), "line": c.get("line"), "body": c.get("body") or ""})
        for c in self._pages("repos/%s/issues/%s/comments" % (repo, pr)):
            if (c.get("user") or {}).get("login") != self.self_login and parse_ts(c.get("created_at")) > since_ts:
                out.append({"kind": "comment", "id": c.get("id"), "author": c["user"]["login"],
                            "body": c.get("body") or ""})
        for r in self._pages("repos/%s/pulls/%s/reviews" % (repo, pr)):
            if ((r.get("user") or {}).get("login") != self.self_login and (r.get("body") or "").strip()
                    and parse_ts(r.get("submitted_at")) > since_ts):
                out.append({"kind": "review", "id": r.get("id"), "author": r["user"]["login"],
                            "body": r.get("body") or ""})
        return out

    def review_state(self, repo: str, pr: str) -> Tuple[List[Thread], Optional[str]]:
        owner, name = repo.split("/", 1)
        q = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)"
             "{reviewDecision reviewThreads(first:100){nodes{isResolved comments(first:1){nodes"
             "{databaseId path line author{login} body}}}}}}}")
        d = self._json(["api", "graphql", "-f", "query=" + q, "-F", "o=" + owner, "-F", "r=" + name,
                        "-F", "n=" + str(pr)]) or {}
        prd = ((d.get("data") or {}).get("repository") or {}).get("pullRequest") or {}
        threads = []
        for t in (prd.get("reviewThreads") or {}).get("nodes") or []:
            c = ((t.get("comments") or {}).get("nodes") or [{}])[0]
            threads.append({"isResolved": bool(t.get("isResolved")), "id": c.get("databaseId"),
                            "author": (c.get("author") or {}).get("login") or "", "path": c.get("path"),
                            "line": c.get("line"), "body": (c.get("body") or "")[:500]})
        return threads, prd.get("reviewDecision")

    def latest_commit_ts(self, repo: str, pr: str) -> float:
        best = 0.0
        for c in self._pages("repos/%s/pulls/%s/commits" % (repo, pr)):
            commit = c.get("commit") or {}
            best = max(best, parse_ts((commit.get("committer") or {}).get("date")
                                      or (commit.get("author") or {}).get("date")))
        return best

    def latest_reviewer_ts(self, repo: str, pr: str) -> float:
        best = 0.0
        for r in self._pages("repos/%s/pulls/%s/reviews" % (repo, pr)):
            if (r.get("user") or {}).get("login") != self.self_login:
                best = max(best, parse_ts(r.get("submitted_at")))
        for ep in ("repos/%s/pulls/%s/comments", "repos/%s/issues/%s/comments"):
            for c in self._pages(ep % (repo, pr)):
                if (c.get("user") or {}).get("login") != self.self_login:
                    best = max(best, parse_ts(c.get("created_at")))
        return best
