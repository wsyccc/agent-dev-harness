"""The PR review loop — always on the same rolling feature PR.

Deterministic layer (this module): collect feedback, decide "clean", keep the ``pr_since_ts``
watermark, bound the rounds, coordinate multi-repo features ("every repo clean" before advancing),
write state. Judgement layer (an agent turn): for each finding decide valid / invalid / unsure;
fix or rebut with evidence; reply 1:1; resolve; escalate true design disputes to arbiter C.

Three deadlocks this loop was bitten by, and the fix for each (all covered by tests):

1. **Waiting forever for a review that will never come.** The old check was "has a review arrived
   after my watermark?", and the watermark moved on every successful respond — even a reply-only
   round with no new commit. No new commit -> nothing to review -> waits forever. Fix: compare the
   reviewer's latest activity with the PR's **latest commit time** (:meth:`_reviewer_saw_latest`).
2. **A forgotten unresolved thread.** The reviewer has seen the latest push, there is no new
   feedback, but one thread was never resolved -> not clean, nothing to respond to, rounds frozen.
   Fix: feed the still-unresolved threads themselves back in as feedback (counts as a round, so the
   round bound still applies).
3. **Stalled with nothing actionable** (e.g. ``CHANGES_REQUESTED`` with zero threads). Fix: a separate
   stall counter; after ``MAX_REVIEW_STALL_TICKS`` -> needs_human.

The watermark only moves when the feedback was really handled (respond OK, not rate-limited, any
arbitration applied); otherwise the next tick sees the same feedback again. A rate-limited turn is
not a review round.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from ..dispatch.agents import ROLE_A, ROLE_B, AgentRunner
from ..dispatch.feature import orchestrator, schema, state
from . import arbiter
from .codehost import CodeHost, parse_ts

_PR_NUM_RE = re.compile(r"(\d+)\s*$")


def pr_number(pr: str) -> str:
    """``https://…/pull/984`` or ``984`` -> ``984`` (state keeps the URL for humans; APIs want the number)."""
    s = str(pr or "").strip().rstrip("/")
    m = _PR_NUM_RE.search(s)
    return m.group(1) if m else s


def is_clean(threads: Optional[List[Dict[str, Any]]], review_decision: Optional[str]) -> Tuple[bool, str]:
    """APPROVED, or (zero unresolved threads and not CHANGES_REQUESTED). Many reviewers only leave
    threads and never press Approve, so requiring APPROVED would never terminate."""
    unresolved = [t for t in (threads or []) if not t.get("isResolved")]
    if review_decision == "APPROVED":
        return True, "reviewDecision=APPROVED"
    if unresolved:
        return False, "%d unresolved review thread(s)" % len(unresolved)
    if review_decision == "CHANGES_REQUESTED":
        return False, "reviewDecision=CHANGES_REQUESTED"
    return True, "0 unresolved, reviewDecision=%s" % (review_decision or "null")


def build_respond_prompt(*, repo: str, pr: str, feedback: List[Dict[str, Any]], kind: str) -> str:
    items = []
    for i, it in enumerate(feedback, 1):
        loc = " %s:%s" % (it.get("path"), it.get("line")) if it.get("kind") == "inline" else ""
        items.append("%d. [%s id=%s by %s%s] %s" % (i, it.get("kind"), it.get("id"), it.get("author"), loc,
                                                     (it.get("body") or "").strip()[:300]))
    role = "the design author (A)" if kind == "design" else "the implementing engineer (B)"
    stage = ("DESIGN review: there is no code yet; address feedback by editing docs/<feature>/design.md."
             if kind == "design" else
             "IMPLEMENTATION review: fix valid findings in code; small design tweaks go into design.md; "
             "design-directional findings beyond code scope must be flagged, not silently absorbed.")
    return (
        "You are %s on repo `%s`, PR %s. %s\n"
        "Do NOT blindly trust the reviewer. For EACH item decide VALID / INVALID / UNSURE. VALID: fix it. "
        "INVALID: do not change anything; rebut in English with evidence. UNSURE: say so.\n"
        "Decisions already settled in the approved design.md are authoritative: politely decline requests "
        "to change them unless they are a genuine correctness bug.\n"
        "Commit and push to the SAME branch (one rolling PR — no new branch, no new PR). Reply 1:1 in each "
        "thread, resolve what you addressed, and end every reply with %r. Never merge.\n"
        "If a finding is a design dispute you cannot resolve against design.md, leave the thread open and "
        "escalate it.\n\nEnd with exactly one fenced json block:\n"
        '{"applied": <n>, "escalate": [{"point": "...", "b_view": "...", "design_view": "..."}]}\n\n%s'
        % (role, repo, pr, stage, schema.REPLY_MARKER, "\n".join(items) or "(scan the PR)"))


def build_apply_prompt(*, repo: str, pr: str, verdicts: List[Dict[str, Any]]) -> str:
    body = "\n".join("%d. POINT: %s\n   VERDICT (binding): %s\n   RATIONALE: %s"
                     % (i, v.get("point"), v.get("verdict"), v.get("rationale"))
                     for i, v in enumerate(verdicts, 1))
    return ("Arbiter C has made binding calls on escalated findings for `%s` PR %s. Apply each one (code or "
            "design.md change, or the rebuttal it dictates), reply in the thread, resolve it, append %r to "
            "every reply, push to the same branch. Do not merge.\n\n%s" % (repo, pr, schema.REPLY_MARKER, body))


class ReviewLoop:
    def __init__(self, host: CodeHost, runner: AgentRunner):
        self.host, self.runner = host, runner

    # ── checks ────────────────────────────────────────────────────────────────────────────────
    def _reviewer_saw_latest(self, repo: str, pr: str) -> bool:
        """Fail closed: no commit timestamp available -> keep waiting, never call it clean."""
        commit_ts = self.host.latest_commit_ts(repo, pr)
        if commit_ts <= 0:
            return False
        return self.host.latest_reviewer_ts(repo, pr) >= commit_ts

    def _unresolved_as_feedback(self, threads: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [{"kind": "inline", **{k: t.get(k) for k in ("id", "author", "path", "line", "body")}}
                for t in threads if not t.get("isResolved") and t.get("author") != self.host.self_login]

    def _escalate(self, *, repo: str, repo_dir: str, pr: str, feature: str,
                  escalations: List[Dict[str, Any]], session_id: Optional[str]) -> Dict[str, Any]:
        verdicts = []
        for e in escalations:
            v = arbiter.arbitrate(self.runner, feature=feature, dispute=e.get("point", ""),
                                  a_view=e.get("design_view", ""), b_view=e.get("b_view", ""),
                                  repo_dir=repo_dir)
            verdicts.append({"point": e.get("point"), **v})
        res = self.runner.spawn(build_apply_prompt(repo=repo, pr=pr, verdicts=verdicts), cwd=repo_dir,
                                role=ROLE_B, task="apply/%s#%s" % (repo, pr), session_id=session_id)
        return {"verdicts": verdicts, "apply_ok": res.ok, "apply_session_id": res.session_id,
                "rate_limited": res.rate_limited}

    # ── one tick ──────────────────────────────────────────────────────────────────────────────
    def tick(self, state_path: str, *, kind: str, repo_dirs: Dict[str, str],
             now_iso: Optional[str] = None) -> Dict[str, Any]:
        """At most one respond turn per tick. Returns ``{action: needs_human|responded|waiting|advanced}``."""
        st = state.load(state_path)
        if orchestrator.review_rounds_exceeded(st):
            state.merge(state_path, {"status": schema.FS_NEEDS_HUMAN})
            return {"action": "needs_human", "reason": "review_rounds>=%d" % schema.MAX_REVIEW_ROUNDS}
        repos = sorted(r for r, url in (st.get("feature_pr") or {}).items() if url)
        if not repos:
            return {"action": "waiting", "reason": "no PR yet"}

        since_map = st.get("pr_since_ts") or {}
        results: Dict[str, Tuple[bool, str]] = {}
        pending_reviewer: List[str] = []
        stuck: List[str] = []
        for repo in repos:
            repo_dir = repo_dirs.get(repo)
            if not repo_dir:
                results[repo] = (False, "no local checkout configured for %s" % repo)
                continue
            pr = pr_number(st["feature_pr"][repo])
            feedback = self.host.collect_feedback(repo, pr, parse_ts(since_map.get(repo)))
            if not feedback:
                if not self._reviewer_saw_latest(repo, pr):
                    results[repo] = (False, "reviewer has not reviewed the latest push yet")
                    pending_reviewer.append(repo)
                    continue
                threads, decision = self.host.review_state(repo, pr)
                clean, why = is_clean(threads, decision)
                if clean:
                    results[repo] = (True, why)
                    continue
                feedback = self._unresolved_as_feedback(threads)          # deadlock fix 2
                if not feedback:
                    results[repo] = (False, why)
                    stuck.append(repo)                                    # deadlock fix 3
                    continue
            return self._respond(state_path, st, kind=kind, repo=repo, repo_dir=repo_dir, pr=pr,
                                 feedback=feedback, now_iso=now_iso)

        not_clean = {r: why for r, (ok, why) in results.items() if not ok}
        if not_clean:
            if stuck and not pending_reviewer:
                stall = int(st.get("review_stall_ticks", 0)) + 1
                if stall >= schema.MAX_REVIEW_STALL_TICKS:
                    state.merge(state_path, {"status": schema.FS_NEEDS_HUMAN, "review_stall_ticks": stall})
                    return {"action": "needs_human", "not_clean": not_clean,
                            "reason": "stalled %d ticks: reviewed but not clean, nothing actionable" % stall}
                state.merge(state_path, {"review_stall_ticks": stall})
            elif st.get("review_stall_ticks"):
                state.merge(state_path, {"review_stall_ticks": 0})
            return {"action": "waiting", "not_clean": not_clean}

        if kind == "design":
            cur = state.current_task(st) or {}
            state.merge(state_path, {"design_status": "clean", "status": schema.FS_TASK_IMPL,
                                     "current_task": cur.get("id"), "review_rounds": 0,
                                     "review_stall_ticks": 0})
            return {"action": "advanced", "to": schema.FS_TASK_IMPL}
        cur = state.current_task(st)
        if cur is not None:
            state.set_task_status(state_path, st, cur.get("id"), schema.TS_CLEAN)
        return {"action": "advanced", "task": (cur or {}).get("id"), "to": schema.TS_CLEAN}

    def _respond(self, state_path: str, st: Dict[str, Any], *, kind: str, repo: str, repo_dir: str,
                 pr: str, feedback: List[Dict[str, Any]], now_iso: Optional[str]) -> Dict[str, Any]:
        # implementation rounds resume B's session (it wrote the code); design rounds start A fresh
        sess = (st.get("session_ids") or {}).get("B") if kind == "impl" else None
        res = self.runner.spawn(build_respond_prompt(repo=repo, pr=pr, feedback=feedback, kind=kind),
                                cwd=repo_dir, role=ROLE_B if kind == "impl" else ROLE_A,
                                task="respond/%s/%s#%s" % (kind, repo, pr), session_id=sess)
        escalations = (res.payload or {}).get("escalate") or []
        arb, latest_sid = None, res.session_id
        if kind == "impl" and res.ok and escalations:
            arb = self._escalate(repo=repo, repo_dir=repo_dir, pr=pr, feature=st.get("feature", ""),
                                 escalations=escalations, session_id=res.session_id)
            latest_sid = arb.get("apply_session_id") or latest_sid
        apply_failed = arb is not None and not arb.get("apply_ok")
        handled = res.ok and not res.rate_limited and not apply_failed
        updates: Dict[str, Any] = {}
        if not res.rate_limited:
            updates["review_rounds"] = int(st.get("review_rounds", 0)) + 1  # arbitration inside = still 1 round
        if st.get("review_stall_ticks"):
            updates["review_stall_ticks"] = 0
        if handled:
            updates["pr_since_ts"] = {repo: now_iso or datetime.now(timezone.utc).isoformat()}
        if kind == "impl" and latest_sid:
            updates["session_ids"] = {"B": latest_sid}
        state.merge(state_path, updates)
        return {"action": "responded", "repo": repo, "pr": pr, "feedback_count": len(feedback),
                "ok": res.ok, "rate_limited": res.rate_limited or bool(arb and arb.get("rate_limited")),
                "escalated": len(escalations), "apply_failed": apply_failed}
