"""Execution layer: turns ``orchestrator.decide`` into side effects, one step at a time.

``step()`` is called repeatedly by an unattended loop. Every failure path is bounded:

* agent turn fails (not rate-limited) -> counted; ``MAX_SPAWN_FAIL_ATTEMPTS`` in a row -> needs_human;
* rate-limited -> *not* counted (usage windows are transient; the loop sleeps and retries);
* B's push rejected by the pre-push hook -> the hook output is fed to B's next turn to fix;
  ``MAX_IMPL_PUSH_ATTEMPTS`` -> needs_human. The hook is never skipped.

B writes code but does **not** commit; this module commits and pushes, so the commit message,
branch and push discipline are deterministic.
"""
from __future__ import annotations

import os
import subprocess
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Protocol

from . import orchestrator, schema, state
from ..agents import ROLE_A, ROLE_B, AgentResult, AgentRunner
from ...review.reviewloop import ReviewLoop


class GitOps(Protocol):
    def commit_push(self, repo_dir: str, branch: str, message: str,
                    paths: Optional[List[str]] = None) -> Dict[str, Any]: ...


class SubprocessGit:
    """commit + push via the git CLI. Hooks always run: there is no code path that adds --no-verify."""

    def _git(self, repo_dir: str, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=repo_dir, capture_output=True, text=True)

    def commit_push(self, repo_dir: str, branch: str, message: str,
                    paths: Optional[List[str]] = None) -> Dict[str, Any]:
        add = self._git(repo_dir, "add", "--", *(paths or ["."]))
        if add.returncode != 0:
            return {"pushed": False, "push_failed": True, "push_error": add.stderr[-2000:]}
        if not self._git(repo_dir, "diff", "--cached", "--quiet").returncode:
            return {"pushed": False, "push_failed": False, "nothing_to_commit": True}
        c = self._git(repo_dir, "commit", "-m", message)
        if c.returncode != 0:  # pre-commit hook said no
            return {"pushed": False, "push_failed": True, "push_error": (c.stdout + c.stderr)[-4000:]}
        p = self._git(repo_dir, "push", "origin", "HEAD:refs/heads/%s" % branch)
        if p.returncode != 0:  # pre-push hook (or remote) said no
            return {"pushed": False, "push_failed": True, "push_error": (p.stdout + p.stderr)[-4000:]}
        return {"pushed": True, "push_failed": False}


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return ""


def _design_md(repo_dir: str, feature: str) -> str:
    return os.path.join(repo_dir, "docs", feature, "design.md")


def _plan_md(repo_dir: str, feature: str, tid: str) -> str:
    return os.path.join(repo_dir, "docs", feature, "tasks", "%s.md" % tid)


def progress_summary(st: Dict[str, Any]) -> str:
    cur = st.get("current_task")
    marks = {True: "done", False: "todo"}
    lines = ["%s %s %s [%s]" % ("->" if t.get("id") == cur else marks[t.get("status") == schema.TS_CLEAN],
                                t.get("id"), t.get("title", ""), t.get("status"))
             for t in st.get("tasks") or []]
    return "\n".join(lines) or "(no tasks yet)"


class Executor:
    def __init__(self, runner: AgentRunner, loop: ReviewLoop, git: Optional[GitOps] = None):
        self.runner, self.loop, self.git = runner, loop, git or SubprocessGit()

    def step(self, state_path: str, *, repo_dirs: Dict[str, str], now_iso: Optional[str] = None) -> Dict[str, Any]:
        st = state.load(state_path)
        d = orchestrator.decide(st)
        a = d["action"]
        if a == "review_tick":
            return self.loop.tick(state_path, kind=d["kind"], repo_dirs=repo_dirs, now_iso=now_iso)
        if a == "spawn_plan":
            return self._plan(state_path, st, d["task"], repo_dirs)
        if a == "spawn_impl":
            return self._impl(state_path, st, d["task"], repo_dirs, now_iso)
        if a == "advance_task":
            return self._advance(state_path, st)
        if a == "feature_done":
            state.merge(state_path, {"status": schema.FS_FEATURE_DONE})
            return {"action": "feature_done"}
        if a == "finalize":
            return {"action": "finalized", "note": "PR left for a human to merge"}
        return d

    # ── helpers ───────────────────────────────────────────────────────────────────────────────
    @staticmethod
    def _task(st: Dict[str, Any], tid: str) -> Dict[str, Any]:
        return next((t for t in st.get("tasks") or [] if t.get("id") == tid), {})

    @staticmethod
    def _repo(task: Dict[str, Any], repo_dirs: Dict[str, str]) -> tuple:
        repo = task.get("repo")
        if repo not in repo_dirs:
            repo = sorted(repo_dirs)[0]
        return repo, repo_dirs[repo]

    def _failed(self, state_path: str, st: Dict[str, Any], res: AgentResult, action: str, tid: str) -> Dict[str, Any]:
        if res.rate_limited:
            return {"action": action, "task": tid, "rate_limited": True, "until": res.wait_until}
        n = int(st.get("spawn_fail_attempts", 0)) + 1
        if n >= schema.MAX_SPAWN_FAIL_ATTEMPTS:
            state.merge(state_path, {"status": schema.FS_NEEDS_HUMAN, "spawn_fail_attempts": n})
            return {"action": "needs_human", "reason": "%s failed %d times in a row" % (action, n), "task": tid}
        state.merge(state_path, {"spawn_fail_attempts": n})
        return {"action": action, "task": tid, "attempt": n}

    # ── actions ───────────────────────────────────────────────────────────────────────────────
    def _plan(self, state_path: str, st: Dict[str, Any], tid: str, repo_dirs: Dict[str, str]) -> Dict[str, Any]:
        task = self._task(st, tid)
        _, repo_dir = self._repo(task, repo_dirs)
        feature = st["feature"]
        prompt = ("You are A, the designer of feature `%s`. Write the implementation plan for task %s (%s) "
                  "to %s (local file, do not commit). If the plan needs a design change, edit design.md.\n\n"
                  "DESIGN:\n%s\n\nPROGRESS:\n%s\n\nEnd with one fenced json block: "
                  '{"plan_written": true, "design_md_updated": <bool>}'
                  % (feature, tid, task.get("title", ""), _plan_md(repo_dir, feature, tid),
                     _read(_design_md(repo_dir, feature)), progress_summary(st)))
        res = self.runner.spawn(prompt, cwd=repo_dir, role=ROLE_A, task="plan/%s" % tid)
        if not res.ok:
            return self._failed(state_path, st, res, "plan_failed", tid)
        state.merge(state_path, {"spawn_fail_attempts": 0})
        state.set_task_status(state_path, state.load(state_path), tid, schema.TS_IMPL)
        return {"action": "planned", "task": tid}

    def _impl(self, state_path: str, st: Dict[str, Any], tid: str, repo_dirs: Dict[str, str],
              now_iso: Optional[str]) -> Dict[str, Any]:
        task = self._task(st, tid)
        repo, repo_dir = self._repo(task, repo_dirs)
        feature = st["feature"]
        retry = int(st.get("impl_push_attempts", 0)) > 0
        hook = ("\n\nYOUR PREVIOUS PUSH WAS REJECTED BY THE HOOK. Fix exactly this (never skip hooks):\n%s"
                % st.get("last_push_error", "")) if retry else ""
        prompt = ("You are B, implementing task %s (%s) of feature `%s`. Follow the plan; keep design.md "
                  "authoritative. Write code and tests; do NOT commit or push.\n\nPLAN:\n%s\n\nDESIGN:\n%s%s\n\n"
                  'End with one fenced json block: {"files_changed": ["path", ...]}'
                  % (tid, task.get("title", ""), feature, _read(_plan_md(repo_dir, feature, tid)),
                     _read(_design_md(repo_dir, feature)), hook))
        sess = (st.get("session_ids") or {}).get("B") if retry else None
        res = self.runner.spawn(prompt, cwd=repo_dir, role=ROLE_B, task="impl/%s" % tid, session_id=sess)
        if not res.ok:
            return self._failed(state_path, st, res, "impl_failed", tid)
        files = [os.path.relpath(f, repo_dir) if os.path.isabs(f) else f
                 for f in (res.payload or {}).get("files_changed") or []]
        cp = self.git.commit_push(repo_dir, st["branch"], "%s: %s %s" % (feature, tid, task.get("title", "")),
                                  paths=files or None)
        base = {"spawn_fail_attempts": 0, "session_ids": {"B": res.session_id}}
        if cp.get("push_failed"):
            n = int(st.get("impl_push_attempts", 0)) + 1
            upd = dict(base, impl_push_attempts=n, last_push_error=cp.get("push_error", ""))
            if n >= schema.MAX_IMPL_PUSH_ATTEMPTS:
                upd["status"] = schema.FS_NEEDS_HUMAN
                state.merge(state_path, upd)
                return {"action": "needs_human", "reason": "hooks rejected the push %d times" % n, "task": tid}
            state.merge(state_path, upd)
            return {"action": "impl_push_rejected", "task": tid, "attempt": n}
        upd = dict(base, impl_push_attempts=0, last_push_error="")
        if cp.get("pushed"):
            upd["pr_since_ts"] = {repo: now_iso or datetime.now(timezone.utc).isoformat()}
        state.merge(state_path, upd)
        state.set_task_status(state_path, state.load(state_path), tid, schema.TS_REVIEW)
        return {"action": "implemented", "task": tid, "repo": repo, "commit": cp}

    def _advance(self, state_path: str, st: Dict[str, Any]) -> Dict[str, Any]:
        nxt = state.next_pending_task(st)
        if nxt is None:
            state.merge(state_path, {"status": schema.FS_FEATURE_DONE})
            return {"action": "feature_done"}
        state.merge(state_path, {"current_task": nxt.get("id"), "review_rounds": 0, "review_stall_ticks": 0,
                                 "impl_push_attempts": 0, "spawn_fail_attempts": 0, "last_push_error": ""})
        return {"action": "advanced_task", "to_task": nxt.get("id")}
