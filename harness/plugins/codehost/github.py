"""``github`` code-host plugin: :class:`~harness.review.codehost.CodeHost` over the ``gh`` CLI.

REST (paginated) for comments, reviews and commits; one GraphQL query for review-thread resolution
state and ``reviewDecision``. Needs ``gh`` installed and authenticated (``HARNESS_GH_BIN``) and the
login the harness acts as (``HARNESS_CODEHOST_LOGIN``): its own comments are never feedback. When a
person reviews with that same account (``HARNESS_CODEHOST_SHARED_LOGIN=1``), only comments that carry
the harness's hidden marker count as its own.

Comments, reviews and threads of people outside the project are ignored (:mod:`harness.plugins.trust`).
"""
from __future__ import annotations

import json
import subprocess
from typing import Any, List, Optional, Sequence, Tuple

from ...dispatch.feature.schema import REPLY_MARKER
from ...review.codehost import FeedbackItem, Thread, parse_ts
from ..trust import is_trusted


class GitHubCLI:
    """Implementation over the ``gh`` CLI (REST + one GraphQL query for thread resolution state)."""

    def __init__(self, self_login: Optional[str], *, gh: str = "gh", shared_login: bool = False,
                 trusted: Sequence[str] = ()):
        if not self_login:
            raise ValueError("the github plugin needs the login the harness acts as "
                             "(HARNESS_CODEHOST_LOGIN): without it, its own replies would count as feedback")
        self.self_login, self.gh = self_login, gh
        self.shared_login, self.trusted = shared_login, tuple(trusted)

    def _counts(self, item: dict, association: str = "author_association") -> bool:
        """Is this comment / review (REST or GraphQL shape) feedback: from the project, not our own?"""
        login = (item.get("user") or item.get("author") or {}).get("login")
        if login == self.self_login and not (self.shared_login and REPLY_MARKER not in (item.get("body") or "")):
            return False
        return is_trusted(login, item.get(association), self.trusted)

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
            if self._counts(c) and parse_ts(c.get("created_at")) > since_ts:
                out.append({"kind": "inline", "id": c.get("id"), "author": c["user"]["login"],
                            "path": c.get("path"), "line": c.get("line"), "body": c.get("body") or ""})
        for c in self._pages("repos/%s/issues/%s/comments" % (repo, pr)):
            if self._counts(c) and parse_ts(c.get("created_at")) > since_ts:
                out.append({"kind": "comment", "id": c.get("id"), "author": c["user"]["login"],
                            "body": c.get("body") or ""})
        for r in self._pages("repos/%s/pulls/%s/reviews" % (repo, pr)):
            if (self._counts(r) and (r.get("body") or "").strip()
                    and parse_ts(r.get("submitted_at")) > since_ts):
                out.append({"kind": "review", "id": r.get("id"), "author": r["user"]["login"],
                            "body": r.get("body") or ""})
        return out

    def review_state(self, repo: str, pr: str) -> Tuple[List[Thread], Optional[str]]:
        owner, name = repo.split("/", 1)
        q = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){pullRequest(number:$n)"
             "{reviewDecision reviewThreads(first:100){nodes{isResolved comments(first:1){nodes"
             "{databaseId path line author{login} authorAssociation body}}}}}}}")
        d = self._json(["api", "graphql", "-f", "query=" + q, "-f", "o=" + owner, "-f", "r=" + name,
                        "-F", "n=" + str(pr)]) or {}
        prd = ((d.get("data") or {}).get("repository") or {}).get("pullRequest") or {}
        threads = []
        for t in (prd.get("reviewThreads") or {}).get("nodes") or []:
            c = ((t.get("comments") or {}).get("nodes") or [{}])[0]
            own = (c.get("author") or {}).get("login") == self.self_login
            if not own and not self._counts(c, "authorAssociation"):
                continue                        # an outsider's thread neither blocks nor instructs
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
            if self._counts(r):
                best = max(best, parse_ts(r.get("submitted_at")))
        for ep in ("repos/%s/pulls/%s/comments", "repos/%s/issues/%s/comments"):
            for c in self._pages(ep % (repo, pr)):
                if self._counts(c):
                    best = max(best, parse_ts(c.get("created_at")))
        return best

    # ── pull requests (:class:`~harness.review.codehost.PullRequests`) ───────────────────────────
    def _run(self, *args: str, stdin: Optional[str] = None) -> str:
        p = subprocess.run([self.gh, *args], capture_output=True, text=True, input=stdin)
        if p.returncode != 0:
            raise RuntimeError("gh %s failed: %s" % (" ".join(args[:2]), p.stderr.strip()[-300:]))
        return p.stdout

    def create_pr(self, repo: str, *, branch: str, base: str, title: str, body: str) -> str:
        have = self._json(["pr", "list", "-R", repo, "--head", branch, "--state", "all", "--json", "url"]) or []
        if have:
            return have[0]["url"]
        out = self._run("pr", "create", "-R", repo, "--head", branch, "--base", base, "--title", title,
                        "--body-file", "-", stdin=body)
        return out.strip().split("\n")[-1]

    def pr_state(self, repo: str, pr: str) -> str:
        return str((self._json(["pr", "view", str(pr), "-R", repo, "--json", "state"]) or {}).get("state") or "")

    def comment(self, repo: str, pr: str, text: str) -> None:
        self._run("pr", "comment", str(pr), "-R", repo, "--body-file", "-", stdin=text)
