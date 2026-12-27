"""The service loop (IO). Decisions are in :mod:`.flow`; this module does what they say.

One :meth:`Service.tick` looks at every ticket once. Everything it must remember is in
``<HARNESS_SERVICE_DIR>/tickets.json``, written before the side effect it announces, so the service may be
killed at any point and carries on at the next start; agent jobs run in their own processes and survive
a restart of the service.

Messages (ticket status, comments, notifications) go through the row's ``outbox`` and are removed once
sent: a tracker that is down delays them, a crash can at worst send one twice. "Ready" is only believed
when the outbox is empty — before that it may be our own label we have not taken off yet.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import subprocess
import time
from typing import Any, Callable, Dict, List, Optional, Sequence

from ..core import config as C
from ..core import plugins, statestore
from ..dispatch import jobs as J
from ..dispatch.feature.schema import REPLY_MARKER
from ..leakguard import denylist
from ..leakguard.scan import Scanner
from ..pods import scheduler
from . import flow as F
from . import texts as T

NOTIFY_AFTER_ERRORS = 5
SETTINGS = ("HARNESS_SERVICE_REPO", "HARNESS_SERVICE_CHECKOUT")


class PushTrouble(RuntimeError):
    """The push failed for a reason no agent can fix; tried again at the next tick."""


def public_text(cfg: C.Config) -> Callable[[str], str]:
    """Masks secrets, home paths and private terms in what agents write before it is published."""
    try:
        terms = denylist.load_configured(cfg)
    except denylist.DenylistError:
        terms = []                                           # no private list: the built-in shapes still apply
    return Scanner(terms).redact


class Service:
    def __init__(self, cfg: C.Config, *, tracker: Any = None, host: Any = None, notifier: Any = None,
                 log: Callable[[str], None] = lambda s: print(s, flush=True), clock: Callable[[], float] = time.time):
        self.cfg, self.log, self.clock = cfg, log, clock
        self.repo, self.checkout = (cfg.str(SETTINGS[0]), cfg.path(SETTINGS[1]))
        if not self.repo or not self.checkout:
            raise ValueError("set %s and %s" % SETTINGS)
        self.base, self.slots = cfg.str("HARNESS_SERVICE_BASE"), cfg.int("HARNESS_SERVICE_SLOTS")
        self.dir = cfg.path("HARNESS_SERVICE_DIR")
        self.path = os.path.join(self.dir, "tickets.json")
        self.tracker = tracker or plugins.make_tracker(cfg)
        self.host = host or plugins.make_codehost(cfg)
        self.notifier = notifier or plugins.make_notifier(cfg)
        self.clean = public_text(cfg)
        self.rows: Dict[str, Dict] = {}
        self.loop_errors = 0

    # ── state ─────────────────────────────────────────────────────────────────────────────────
    def load(self) -> None:
        self.rows = statestore.load_lenient(self.path).get("tickets") or {}

    def save(self) -> None:
        os.makedirs(self.dir, exist_ok=True)
        statestore.save(self.path, {"repo": self.repo, "tickets": self.rows})

    def lock(self):
        """One service per state directory. -> the open lock file, or None when another one runs."""
        os.makedirs(self.dir, exist_ok=True)
        fh = open(os.path.join(self.dir, "service.lock"), "a", encoding="utf-8")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fh.close()
            return None
        return fh

    def update(self, n: str, *send: Dict, **fields) -> None:
        row = self.rows[n]
        if fields.get("phase", row.get("phase")) != row.get("phase"):
            self.log("ticket %s: %s -> %s" % (n, row.get("phase"), fields["phase"]))
        row.update(fields)
        row.setdefault("outbox", []).extend(send)
        self.save()

    # ── one tick ──────────────────────────────────────────────────────────────────────────────
    def tick(self) -> None:
        self.load()
        try:
            for n in list(self.rows):
                self._guarded(n, self._advance)
            self._take_new()
            for n in list(self.rows):
                self._guarded(n, self._flush)
            self.loop_errors = 0
        except Exception as e:                               # noqa: BLE001 - tracker down, disk full: try again
            self.loop_errors += 1
            self.log("tick failed (%d in a row): %s: %s" % (self.loop_errors, type(e).__name__, e))
            if self.loop_errors == NOTIFY_AFTER_ERRORS:
                self._notify("The service cannot work", "%d ticks failed in a row, it keeps trying.\n%s: %s"
                             % (self.loop_errors, type(e).__name__, e))

    def _guarded(self, n: str, step: Callable[[str], None]) -> None:
        """A problem with one ticket must not stop the others."""
        row = self.rows[n]
        key = "errors_" + step.__name__.strip("_")
        try:
            step(n)
            if row.get(key):
                self.update(n, **{key: 0})
        except Exception as e:                               # noqa: BLE001 - reported, tried again
            count = int(row.get(key) or 0) + 1
            self.update(n, **{key: count})
            self.log("ticket %s: %s: %s (%d in a row)" % (n, type(e).__name__, e, count))
            if count == NOTIFY_AFTER_ERRORS:
                self._notify("Ticket %s is stuck" % n, "The same step failed %d times, it keeps trying.\n%s: %s"
                             % (count, type(e).__name__, e))

    def _notify(self, title: str, text: str) -> None:
        try:
            self.notifier.send(self.clean(title), self.clean(text))
        except Exception as e:                               # noqa: BLE001 - nobody left to tell but the log
            self.log("notification failed: %s: %s" % (type(e).__name__, e))

    def _advance(self, n: str) -> None:
        row = self.rows[n]
        phase = row["phase"]
        if phase == F.DONE:
            return
        if phase == F.STARTING:
            return self._start(n)
        if phase == F.RESUMING:
            return self._resume(n)
        if phase == F.WORKING:
            outcome = self._outcome(row["job"])
            alive = J.driver_running(J.job_dir(self.cfg, row["job"]))
            a = F.after_job(row, outcome, driver_alive=alive, since_spawn_s=self.clock() - row.get("spawned", 0))
            if a.do == "restart":
                self.update(n, restarts=int(row.get("restarts") or 0) + 1, spawned=self.clock())
                J.spawn_driver(self.cfg, row["job"])
            elif a.do == "publish":
                self._publish(n, outcome or {})
            elif a.do == "ask":
                self._ask(n, a.why, (outcome or {}).get("report") or "")
            return
        self._watch(n)

    def _outcome(self, job: str) -> Optional[Dict]:
        try:
            with open(os.path.join(J.job_dir(self.cfg, job), "outcome.json"), encoding="utf-8") as f:
                return json.load(f)
        except (FileNotFoundError, ValueError):              # not there, or being written right now
            return None

    # ── people ────────────────────────────────────────────────────────────────────────────────
    def _ask(self, n: str, why: str, report: str) -> None:
        row = self.rows[n]
        self.update(n, {"to": "status", "text": "needs_human"}, {"to": "ticket", "text": T.needs_person(why, report)},
                    {"to": "notify", "title": "Ticket %s needs you: %s" % (n, row.get("title", "")), "text": why},
                    phase=F.NEEDS_HUMAN)

    def _watch(self, n: str) -> None:
        """A ticket that waits for people: was it merged, closed, commented on, marked ready again?"""
        row = self.rows[n]
        pr = row.get("pr")
        state = self.host.pr_state(self.repo, pr) if pr else None
        issue = None
        if not row.get("outbox"):
            issue = self.tracker.get(n)
        ready = issue is not None and issue.status == "ready"
        items: List[Dict] = []
        if pr and state == "OPEN" and row["phase"] == F.REVIEW:
            seen = set(row.get("feedback_seen") or [])
            items = [i for i in self.host.collect_feedback(self.repo, _pr_number(pr), 0.0) if _item_id(i) not in seen]
        ids = [_item_id(i) for i in items]
        a = F.after_publish(row, pr_state=state, ready=ready, feedback=ids, settling=row.get("settling") or [])
        if a.do == "finish":
            self._remove_worktree(row)
            self.update(n, {"to": "status", "text": "done"}, phase=F.DONE)
        elif a.do == "closed":
            self.update(n, {"to": "status", "text": "needs_human"},
                        {"to": "ticket", "text": T.comment("The pull request was closed without merging. Mark the "
                                                           "ticket ready to start again from scratch.")},
                        phase=F.CLOSED)
        elif a.do == "continue":
            self._continue(n, issue, items)
        elif a.do == "respond":
            self.update(n, phase=F.RESUMING, note=T.respond(items), settling=[], pushes=0,
                        rounds=int(row.get("rounds") or 0) + 1, feedback_seen=(row.get("feedback_seen") or []) + ids)
        elif a.do == "ask":
            self.update(n, feedback_seen=(row.get("feedback_seen") or []) + ids)
            self._ask(n, a.why, "")
        elif sorted(ids) != sorted(row.get("settling") or []):
            self.update(n, settling=ids)

    def _continue(self, n: str, issue: Any, items: List[Dict]) -> None:
        row = self.rows[n]
        if row["phase"] == F.CLOSED or not self._job_usable(row.get("job")):
            return self._claim(issue)
        new = [c for c in _people(issue.comments) if _digest(c) not in (row.get("said") or [])]
        note = T.go_on(new) + ("\n\n" + T.respond(items) if items else "")
        self.update(n, {"to": "status", "text": "working"}, phase=F.RESUMING, note=note, rounds=0, pushes=0, restarts=0,
                    settling=[], said=(row.get("said") or []) + [_digest(c) for c in new],
                    feedback_seen=(row.get("feedback_seen") or []) + [_item_id(i) for i in items])

    # ── agents ────────────────────────────────────────────────────────────────────────────────
    def _busy(self) -> int:
        return sum(1 for r in self.rows.values() if r["phase"] in F.OCCUPIES_SLOT)

    def _take_new(self) -> None:
        listed = self.tracker.list("ready")
        ready = [i for i in listed if self.rows.get(i.number, {}).get("phase", F.DONE) == F.DONE
                 and not self.rows.get(i.number, {}).get("outbox")]
        if not ready:
            return
        outside: Dict[str, Optional[str]] = {}
        for i in ready:
            for d in F.dependencies(i.body):
                if d not in self.rows and d not in outside:
                    got = self.tracker.get(d)
                    outside[d] = got.status if got else None
        by_id = {i.number: i for i in ready}
        waiting = sum(1 for r in self.rows.values() if r["phase"] == F.RESUMING)      # they go first
        plan = scheduler.plan(F.schedule_view(ready, self.rows, outside), self.slots - self._busy() - waiting)
        if plan["cycle"]:
            for n in sorted(set(plan["cycle"])):
                self._refuse(by_id[n], "The tickets depend on each other: %s." % " -> ".join(plan["cycle"]))
            return
        for b in plan["newly_blocked"]:
            self._refuse(by_id[b["ticket"]], "It cannot start: %s." % b["reason"])
        for d in plan["dispatch"]:
            full = self.tracker.get(d["ticket"])
            if full is not None and full.status == "ready":
                self._claim(full)
                self._guarded(d["ticket"], self._start)

    def _refuse(self, issue: Any, why: str) -> None:
        self.rows[issue.number] = {"phase": F.STARTING, "title": issue.title}
        self._ask(issue.number, why, "")

    def _claim(self, issue: Any) -> None:
        """``issue`` was read before the check: a later edit is not in our copy, an earlier one is found."""
        check = getattr(self.tracker, "changed_after_ready", None)
        if check is not None and check(issue.number):
            return self._refuse(issue, "The ticket's text was changed after it was marked ready. Read it again.")
        said = _people(issue.comments)
        self.rows[issue.number] = {"phase": F.STARTING, "title": issue.title, "job": "", "said": [_digest(c) for c in said],
                                   "task": T.task(issue.number, issue.title, issue.body, said)}
        self.update(issue.number, {"to": "status", "text": "working"})
        self.log("ticket %s: taken: %s" % (issue.number, issue.title))

    def _start(self, n: str) -> None:
        row = self.rows[n]
        if not self._job_usable(row.get("job")):
            self._git("fetch", "-q", "origin", "+refs/heads/%s:refs/remotes/origin/%s" % (self.base, self.base))
            jid = "t%s-%s" % (re.sub(r"[^A-Za-z0-9]+", "-", n).strip("-"), secrets.token_hex(3))
            self.update(n, job=jid)
            J.create(self.cfg, repo=self.checkout, task=row["task"], base="refs/remotes/origin/" + self.base, jid=jid)
        self.update(n, phase=F.WORKING, spawned=self.clock(), restarts=0)
        J.spawn_driver(self.cfg, row["job"])

    def _job_usable(self, jid: Optional[str]) -> bool:
        try:
            return bool(jid) and os.path.isdir(J.load_job(self.cfg, str(jid))["worktree"])
        except (OSError, ValueError, KeyError):
            return False

    def _resume(self, n: str) -> None:
        row = self.rows[n]
        if self._busy() >= self.slots:
            return
        if J.resume(self.cfg, row["job"], row["note"]) is None and self._outcome(row["job"]) is not None:
            return                                           # the previous driver is still on its way out
        self.update(n, phase=F.WORKING, spawned=self.clock(), restarts=0)

    # ── git ───────────────────────────────────────────────────────────────────────────────────
    def _git(self, *args: str, cwd: str = "", timeout: float = 300) -> str:
        p = subprocess.run(["git", *args], cwd=cwd or self.checkout, capture_output=True, text=True, errors="replace",
                           stdin=subprocess.DEVNULL, env=C.child_env(set_={"GIT_TERMINAL_PROMPT": "0"}), timeout=timeout)
        if p.returncode != 0:
            raise RuntimeError("git %s: %s" % (args[0], (p.stdout + p.stderr).strip()[-6000:]))
        return p.stdout.strip()

    def _publish(self, n: str, outcome: Dict) -> None:
        """Push the verified branch (with the repository's hooks), then open or update the pull request."""
        row = self.rows[n]
        ref = "refs/heads/" + outcome["branch"]
        try:
            self._git("push", "origin", "%s:%s" % (ref, ref), cwd=outcome["worktree"],
                      timeout=self.cfg.float("HARNESS_SERVICE_PUSH_TIMEOUT_S"))
        except RuntimeError as e:
            if F.push_failure(str(e)) == "infra":
                raise PushTrouble(str(e)[-600:]) from None
            tries = int(row.get("pushes") or 0) + 1
            if tries >= F.MAX_PUSH_REJECTIONS:
                self.update(n, pushes=0)
                return self._ask(n, "The push was refused %d times." % tries, str(e)[-3000:])
            return self.update(n, phase=F.RESUMING, note=T.push_rejected(str(e)), pushes=tries)
        report = self.clean(outcome.get("report") or "")
        if row.get("pr"):
            pr, send = row["pr"], [{"to": "pr", "text": T.comment(report or "Updated.")}]
        else:
            pr = self.host.create_pr(self.repo, branch=outcome["branch"], base=self.base, title=self.clean(row["title"]),
                                     body=T.pr_body(n, report))
            send = [{"to": "ticket", "text": T.comment("Pull request: %s" % pr)}]
        self.update(n, {"to": "status", "text": "review"}, *send,
                    {"to": "notify", "title": "Ticket %s is ready for review: %s" % (n, row["title"]), "text": pr},
                    phase=F.REVIEW, pr=pr, pushes=0, note="")

    def _remove_worktree(self, row: Dict) -> None:
        """Never forced: git keeps a tree with uncommitted work, and so do we. The branch stays."""
        try:
            self._git("worktree", "remove", J.load_job(self.cfg, row["job"])["worktree"])
        except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError) as e:
            self.log("kept the work tree of %s: %s" % (row.get("job"), str(e)[-200:]))

    # ── outbox ────────────────────────────────────────────────────────────────────────────────
    def _flush(self, n: str) -> None:
        row = self.rows[n]
        while row.get("outbox"):
            m = row["outbox"][0]
            if m["to"] == "status":
                self.tracker.set_status(n, m["text"])
            elif m["to"] == "ticket":
                self.tracker.comment(n, self.clean(m["text"]))
            elif m["to"] == "pr":
                self.host.comment(self.repo, row["pr"], m["text"])
            else:
                self._notify(m["title"], m["text"])
            row["outbox"].pop(0)
            self.save()


def _people(comments: Sequence[str]) -> List[str]:
    return [c for c in comments if REPLY_MARKER not in c]


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _item_id(item: Dict) -> str:
    return "%s:%s" % (item.get("kind"), item.get("id"))


def _pr_number(pr: str) -> str:
    return pr.rstrip("/").rsplit("/", 1)[-1]
