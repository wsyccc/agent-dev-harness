"""``github`` tracker plugin: :class:`~harness.core.tracker.IssueTracker` over GitHub Issues (``gh``).

A status is a label (``<prefix>ready``, ``working``, ``review``, ``needs-human``); a closed issue is
``done``. Only people with triage permission can set labels on GitHub, so **the ready label is the
authorisation to run an agent on the text of an issue** — anyone may write an issue in a public
repository, nobody outside the project can start one. For the same reason comments are only passed on
when their author belongs to the project (or is listed in ``HARNESS_TRUSTED_LOGINS``).
"""
from __future__ import annotations

import json
import subprocess
from typing import List, Optional, Sequence

from ...core.tracker import Issue
from ..trust import is_trusted

READY, WORKING, REVIEW, NEEDS_HUMAN, DONE = "ready", "working", "review", "needs_human", "done"
#: status -> label suffix. ``ready`` first: a person who adds it to a stuck issue means "go on".
LABELS = {READY: "ready", NEEDS_HUMAN: "needs-human", REVIEW: "review", WORKING: "working"}
_ABOUT = {READY: ("0e8a16", "An agent may work on this"), WORKING: ("fbca04", "An agent is working on this"),
          REVIEW: ("1d76db", "The agent's pull request waits for review"),
          NEEDS_HUMAN: ("d93f0b", "The agent needs a person")}
FIELDS = "number,title,body,labels,state"
LIMIT = 500


class GitHubIssues:
    def __init__(self, repo: str, *, gh: str = "gh", prefix: str = "agent:", trusted: Sequence[str] = ()):
        if repo.count("/") != 1 or not all(repo.split("/")):
            raise ValueError("the github tracker needs HARNESS_SERVICE_REPO=owner/name")
        self.repo, self.gh, self.prefix, self.trusted = repo, gh, prefix, tuple(trusted)

    def _run(self, *args: str, stdin: Optional[str] = None) -> str:
        p = subprocess.run([self.gh, *args, "-R", self.repo], capture_output=True, text=True, input=stdin)
        if p.returncode != 0:
            raise RuntimeError("gh %s failed: %s" % (" ".join(args[:2]), p.stderr.strip()[-300:]))
        return p.stdout

    def _status(self, d: dict) -> str:
        if str(d.get("state") or "").upper() in ("CLOSED", "MERGED"):      # "Depends on" may name a pull request
            return DONE
        names = {x.get("name") for x in d.get("labels") or []}
        return next((s for s, suffix in LABELS.items() if self.prefix + suffix in names), "open")

    def _issue(self, d: dict) -> Issue:
        names = {str(x.get("name")).lower() for x in d.get("labels") or []}
        comments = [c.get("body") or "" for c in d.get("comments") or []
                    if is_trusted((c.get("author") or {}).get("login"), c.get("authorAssociation"), self.trusted)]
        return Issue(number=str(d["number"]), title=d.get("title") or "", body=d.get("body") or "",
                     kind="bug" if "bug" in names else "feature", status=self._status(d), comments=comments)

    def create(self, title: str, body: str = "", kind: str = "feature") -> Issue:
        url = self._run("issue", "create", "--title", title, "--body-file", "-", stdin=body).strip().split("\n")[-1]
        got = self.get(url.rstrip("/").rsplit("/", 1)[-1])
        if got is None:
            raise RuntimeError("the created issue cannot be read back: %s" % url)
        got.kind = kind
        return got

    def get(self, number: str) -> Optional[Issue]:
        try:
            return self._issue(json.loads(self._run("issue", "view", str(number), "--json", FIELDS + ",comments")))
        except RuntimeError as e:
            if "Could not resolve to an issue" in str(e):
                return None
            raise

    def set_status(self, number: str, status: str) -> Issue:
        if status == DONE:
            keep = None
        elif status in LABELS:
            keep = self.prefix + LABELS[status]
        else:
            raise ValueError("unknown status %r" % status)
        before = json.loads(self._run("issue", "view", str(number), "--json", FIELDS))
        have = {x.get("name") for x in before.get("labels") or []}
        drop = sorted(self.prefix + x for x in LABELS.values() if self.prefix + x != keep and self.prefix + x in have)
        args = (["--add-label", keep] if keep and keep not in have else []) + (["--remove-label", ",".join(drop)] if drop else [])
        if args:
            self._run("issue", "edit", str(number), *args)
        if status == DONE and self._status(before) != DONE:
            self._run("issue", "close", str(number))
        got = self.get(number)
        if got is None or got.status != status:
            raise RuntimeError("status write for #%s did not stick" % number)
        return got

    def comment(self, number: str, text: str) -> None:
        self._run("issue", "comment", str(number), "--body-file", "-", stdin=text)

    def list(self, status: Optional[str] = None) -> List[Issue]:
        """Issues with ``status``; without one, the open issues."""
        if status is not None and status not in LABELS:
            raise ValueError("can only list %s" % ", ".join(LABELS))
        label = ["--label", self.prefix + LABELS[status]] if status else []
        rows = json.loads(self._run("issue", "list", "--state", "open", "--limit", str(LIMIT), "--json", FIELDS, *label))
        found = [self._issue(d) for d in rows]
        return [i for i in found if status is None or i.status == status]

    def changed_after_ready(self, number: str) -> bool:
        """Was the title or text edited after a person set the ready label? Outside authors can edit their
        own issue at any time, so an edit after the approval was approved by nobody. Fails closed."""
        owner, name = self.repo.split("/")
        q = ("query($o:String!,$r:String!,$n:Int!){repository(owner:$o,name:$r){issue(number:$n){lastEditedAt "
             "labeled:timelineItems(last:50,itemTypes:LABELED_EVENT){nodes{...on LabeledEvent{createdAt label{name}}}} "
             "renamed:timelineItems(last:1,itemTypes:RENAMED_TITLE_EVENT){nodes{...on RenamedTitleEvent{createdAt}}}}}}")
        p = subprocess.run([self.gh, "api", "graphql", "-f", "query=" + q, "-f", "o=" + owner, "-f", "r=" + name,
                            "-F", "n=" + str(number)], capture_output=True, text=True)
        if p.returncode != 0:
            raise RuntimeError("gh api graphql failed: %s" % p.stderr.strip()[-300:])
        d = json.loads(p.stdout)["data"]["repository"]["issue"]
        ready = [x["createdAt"] for x in d["labeled"]["nodes"] if x["label"]["name"] == self.prefix + LABELS[READY]]
        edits = [x["createdAt"] for x in d["renamed"]["nodes"]] + ([d["lastEditedAt"]] if d["lastEditedAt"] else [])
        return not ready or any(e >= max(ready) for e in edits)      # same UTC format: compares as text

    def missing_labels(self) -> List[str]:
        have = {x["name"] for x in json.loads(self._run("label", "list", "--limit", str(LIMIT), "--json", "name"))}
        return [self.prefix + x for x in LABELS.values() if self.prefix + x not in have]

    def create_labels(self) -> List[str]:
        """Create the labels that do not exist (an existing one is not changed)."""
        todo = self.missing_labels()
        for status, suffix in LABELS.items():
            if self.prefix + suffix in todo:
                color, about = _ABOUT[status]
                self._run("label", "create", self.prefix + suffix, "--color", color, "--description", about)
        return todo
