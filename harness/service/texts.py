"""The words the service sends to agents and people (pure)."""
from __future__ import annotations

from typing import Dict, Iterable, List

from ..dispatch.feature.schema import REPLY_MARKER

RULES = """Rules for this run:
- Read the repository's own instructions first (AGENTS.md, CLAUDE.md, CONTRIBUTING.md), if there are any.
- Write tests for what you change and run the repository's checks.
- Commit on the branch you are on. Do not push, do not open or merge a pull request, do not switch
  branches: that happens outside, after your commits were checked.
- Never skip a git hook. If a hook fails, fix what it reports.
- If something only a person can decide is missing, use the "need a person" command below instead of guessing.
- Your last message is published for reviewers: say what changed, how you checked it, and what is left
  open. No local paths, no secrets."""


def task(number: str, title: str, body: str, comments: Iterable[str]) -> str:
    said = "".join("\n\nComment:\n%s" % c.strip() for c in comments if c.strip())
    return "Work on ticket %s: %s\n\n%s%s\n\n---\n%s" % (number, title, body.strip() or "(no description)", said, RULES)


def go_on(comments: List[str]) -> str:
    said = "\n\n".join(c.strip() for c in comments if c.strip())
    return ("A person looked at the ticket and wants you to go on.%s" %
            ("\n\nThey wrote:\n%s" % said if said else " There is no new comment; try again."))


def respond(items: List[Dict]) -> str:
    lines = []
    for i, it in enumerate(items, 1):
        where = " (%s:%s)" % (it["path"], it.get("line") or "?") if it.get("path") else ""
        lines.append("%d. %s%s:\n%s" % (i, it.get("author"), where, (it.get("body") or "").strip()[:4000]))
    return ("Your pull request got review comments. Judge each one on its merits: if it is right, fix it; if it is "
            "wrong, change nothing and say why, with evidence. Commit (do not push). Do not rewrite commits that "
            "were already published. Your last message is posted as the answer: go through the comments by number."
            "\n\n%s" % "\n\n".join(lines))


def push_rejected(output: str) -> str:
    return ("Pushing your branch was refused. Fix the cause (never skip a hook). If the remote branch has commits you "
            "do not have, fetch and merge them; do not rewrite published commits. Output:\n\n%s" % output[-6000:])


def pr_body(number: str, report: str) -> str:
    return "Ticket: #%s\n\n%s\n\n%s" % (number, report.strip() or "(the agent left no report)", REPLY_MARKER)


def comment(text: str) -> str:
    return "%s\n\n%s" % (text.strip(), REPLY_MARKER)


def needs_person(why: str, report: str) -> str:
    more = "\n\nThe agent's last message:\n\n%s" % report.strip() if report.strip() else ""
    return comment("I need a person here: %s\n\nAnswer in a comment, then mark the ticket ready again.%s" % (why, more))
