"""Unattended dispatch: one task, one isolated git worktree, one headless session, one watchdog.

    python -m harness dispatch start --repo R (--task-file F | --task TEXT) [--agent NAME] [--base REV]
    python -m harness dispatch done  --id ID --note TEXT       # run by the session when finished
    python -m harness dispatch block --id ID --reason TEXT     # run by the session when it needs a person
    python -m harness dispatch status [--id ID]
    python -m harness dispatch stop --id ID                    # the watchdog exits, the work tree stays
    python -m harness dispatch resume --id ID [--note TEXT]    # clear blocked / stopped, resume with a note
    python -m harness dispatch run --id ID                     # the driver (``start`` launches it detached)

``start`` creates ``git worktree add -b <HARNESS_DISPATCH_BRANCH_PREFIX>/<id>`` next to the
repository (or under ``HARNESS_DISPATCH_WORKTREE_ROOT``), writes the job directory
(``HARNESS_DISPATCH_DIR/<id>/``: ``job.json``, ``task.md``, ``events.jsonl``, markers, ``outcome.json``)
and launches the driver in its own session. The driver runs the first turn (``claude -p … --session-id
<uuid>``, cwd = the worktree), then the :class:`~harness.dispatch.watchdog.Watchdog` until a finish
marker, then **verifies** a ``done``: the worktree is clean, still on the job's branch, and has
commits beyond the base (``verified``; no commits = ``no_change``, said as such). A dirty tree or a
wrong branch gets up to :data:`MAX_REPAIRS` repair rounds (the marker is cleared and the session is
told what is wrong) before ending ``unverified``. The driver never pushes or merges: landing the
branch is the caller's decision.

One driver per job (``driver.lock``). The session itself never decides whether the work is done:
it can only *claim* it (``done``); the driver checks. ``HARNESS_DISPATCH_NOTIFY_CMD`` (optional) is
run with the outcome file as its last argument — the seam for chat or mail notifications.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import secrets
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from ..core import config as C
from ..pods import proctree
from . import busy as B
from . import session as S
from . import watchdog as W

MAX_REPAIRS = 2
VERIFIED, NO_CHANGE, UNVERIFIED, CRASHED = "verified", "no_change", "unverified", "crashed"
CANNOT_READ = "cannot read the worktree state"
RC_TIMEOUT, RC_SPAWN_FAILED = 124, 127
LOCK_TRIES = 20
_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def jobs_root(cfg: C.Config) -> str:
    return cfg.path("HARNESS_DISPATCH_DIR")


def job_dir(cfg: C.Config, jid: str) -> str:
    if not jid or os.sep in jid or jid.startswith("."):
        raise ValueError("bad job id %r" % jid)
    return os.path.join(jobs_root(cfg), jid)


def load_job(cfg: C.Config, jid: str) -> dict:
    with open(os.path.join(job_dir(cfg, jid), "job.json"), encoding="utf-8") as f:
        return json.load(f)


def save_job(cfg: C.Config, job: dict) -> None:
    d = job_dir(cfg, job["id"])
    tmp = os.path.join(d, "job.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(job, f, indent=2, ensure_ascii=False)
    os.replace(tmp, os.path.join(d, "job.json"))


def harness_cmd() -> str:
    """How the session calls back into this harness (works from any cwd)."""
    return "env PYTHONPATH=%s %s -m harness" % (shlex.quote(_ROOT), shlex.quote(sys.executable))


def finish_instructions(jid: str, worktree: str, branch: str) -> str:
    h = harness_cmd()
    return ("\n\n---\nYou are running unattended (dispatch job %s) in the git worktree %s, branch %s.\n"
            "Commit your work there with explicit paths; nobody will commit it for you.\n"
            "When you are done:   %s dispatch done --id %s --note '<one-line summary>'\n"
            "If you need a person: %s dispatch block --id %s --reason '<what you need>'\n"
            "Then end with your report as your last message." % (jid, worktree, branch, h, jid, h, jid))


def resume_prompt(jid: str) -> str:
    h = harness_cmd()
    return ("Continue the task. If it is finished, make sure everything is committed and run "
            "`%s dispatch done --id %s --note '<summary>'`; if you need a person, run "
            "`%s dispatch block --id %s --reason '<what you need>'`." % (h, jid, h, jid))


# ── markers ──────────────────────────────────────────────────────────────────────────────────
def read_marker(d: str) -> Optional[Tuple[str, str]]:
    for kind in W.MARKERS:
        try:
            with open(os.path.join(d, kind), encoding="utf-8") as f:
                return kind, f.read().strip()
        except FileNotFoundError:
            continue
    return None


def write_marker(d: str, kind: str, note: str) -> None:
    with open(os.path.join(d, kind), "w", encoding="utf-8") as f:
        f.write("%s %s\n" % (datetime.now(timezone.utc).isoformat(timespec="seconds"), note.strip()))


def clear_markers(d: str) -> None:
    for kind in W.MARKERS:
        try:
            os.remove(os.path.join(d, kind))
        except FileNotFoundError:
            pass


# ── verification (pure) ──────────────────────────────────────────────────────────────────────
def verdict(*, dirty: Optional[bool], branch_now: Optional[str], branch: str, commits: Optional[int]) -> Tuple[str, List[str]]:
    """-> (result, problems). ``None`` inputs = could not be read (a problem, never a pass)."""
    problems = []
    if dirty is None or commits is None or branch_now is None:
        problems.append(CANNOT_READ)
    if dirty:
        problems.append("the worktree has uncommitted changes")
    if branch_now is not None and branch_now != branch:
        problems.append("the worktree is on %r, not on %r" % (branch_now or "(detached)", branch))
    if problems:
        return UNVERIFIED, problems
    return (VERIFIED if commits else NO_CHANGE), []


def _git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def inspect_worktree(job: dict) -> Tuple[str, List[str], int]:
    wt = job["worktree"]
    st = _git(wt, "status", "--porcelain")
    br = _git(wt, "symbolic-ref", "--quiet", "--short", "HEAD")
    n = _git(wt, "rev-list", "--count", "%s..%s" % (job["base_sha"], job["branch"]))
    commits = int(n.stdout.strip()) if n.returncode == 0 and n.stdout.strip().isdigit() else None
    result, problems = verdict(dirty=None if st.returncode else bool(st.stdout.strip()),
                               branch_now=br.stdout.strip() if br.returncode in (0, 1) else None,
                               branch=job["branch"], commits=commits)
    return result, problems, commits or 0


# ── real IO for the watchdog ─────────────────────────────────────────────────────────────────
class JobIO:
    def __init__(self, cfg: C.Config, job: dict):
        self.cfg, self.job, self.d = cfg, job, job_dir(cfg, job["id"])
        self.claude = cfg.str("HARNESS_CLAUDE_BIN")
        self.names = {"claude", os.path.basename(self.claude)}
        self.config_dir = cfg.path("HARNESS_CLAUDE_CONFIG_DIR")

    def marker(self):
        return read_marker(self.d)

    def write_marker(self, kind: str, note: str) -> None:
        write_marker(self.d, kind, note)

    def session_file(self) -> Optional[str]:
        return S.find_session_file(self.job["session_id"], self.config_dir)

    def state(self):
        path = self.session_file()
        return S.session_state(path), path

    def idle_s(self, path: str) -> float:
        return max(0.0, time.time() - S.last_activity(path))

    def occupancy(self, c: W.Counters) -> B.Occupancy:
        rows = B.parse_ps(B.ps_text())
        agents = [pid for pid, cmd in (rows or ()) if B.is_agent(cmd, self.names) and pid != os.getpid()]
        path = self.session_file()
        st = S.session_state(path) if path else S.SessionState(S.EMPTY)
        return B.judge(session_id=self.job["session_id"], worktree=os.path.realpath(self.job["worktree"]),
                       rows=rows, cwds={p: os.path.realpath(x) for p, x in B.cwds_of(agents).items()},
                       transcript_idle_s=self.idle_s(path) if path else None, last_uuid=st.uuid,
                       own_uuid=c.own_last_uuid,
                       own_idle_s=(time.time() - c.own_ended_at) if c.own_ended_at else None, names=self.names)

    def _run(self, argv: List[str]) -> int:
        """One turn in its own process group; a turn that times out is stopped with its whole tree
        (its tests and git commands must not keep writing into the work tree)."""
        n = len([f for f in os.listdir(self.d) if f.startswith("run-")])
        out = os.path.join(self.d, "run-%03d.json" % n)
        try:
            with open(out, "w", encoding="utf-8") as fh:
                p = subprocess.Popen(argv, cwd=self.job["worktree"], stdout=fh, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, start_new_session=True)
                try:
                    return p.wait(timeout=self.cfg.int("HARNESS_AGENT_TIMEOUT_S"))
                except subprocess.TimeoutExpired:
                    res = proctree.kill_tree([p.pid], grace_s=self.cfg.float("HARNESS_KILL_GRACE_S"))
                    self.log("turn_timeout", pid=p.pid, killed=res["targets"], survivors=res["survivors"],
                             note=res["note"])
                    try:
                        p.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                    return RC_TIMEOUT
        except OSError as e:
            self.log("spawn_failed", error=str(e))
            return RC_SPAWN_FAILED

    def extra_args(self) -> List[str]:
        return shlex.split(self.cfg.str("HARNESS_DISPATCH_CLAUDE_ARGS"))

    def first_turn(self, prompt: str) -> int:
        argv = [self.claude, "-p", prompt, "--session-id", self.job["session_id"], "--output-format", "json"]
        if self.job.get("agent"):
            argv += ["--agent", self.job["agent"]]
        return self._run(argv + self.extra_args())

    def run_turn(self, prompt: str) -> int:
        return self._run([self.claude, "-p", prompt, "--resume", self.job["session_id"], "--output-format", "json"]
                         + self.extra_args())

    def log(self, event: str, **fields) -> None:
        W.append_event(os.path.join(self.d, "events.jsonl"), event, **fields)
        print("[%s] %s %s" % (datetime.now().strftime("%H:%M:%S"), event, json.dumps(fields, default=str)), flush=True)

    def now(self) -> datetime:
        return datetime.now(timezone.utc)

    def mono(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        time.sleep(max(0.0, seconds))


def limits(cfg: C.Config) -> W.Limits:
    nudge = cfg.float("HARNESS_WATCH_NUDGE_IDLE_S")
    return W.Limits(poll_s=cfg.float("HARNESS_WATCH_POLL_S"), nudge_idle_s=nudge,
                    own_nudge_s=min(W.Limits.own_nudge_s, nudge), max_rounds=cfg.int("HARNESS_WATCH_MAX_ROUNDS"),
                    no_transcript_max_s=cfg.float("HARNESS_WATCH_NO_TRANSCRIPT_S"),
                    max_busy_s=cfg.float("HARNESS_WATCH_MAX_BUSY_S"),
                    max_limited_s=cfg.float("HARNESS_WATCH_MAX_LIMITED_S"))


def last_report(io: JobIO) -> str:
    def has_text(rec: dict) -> bool:
        return S.is_dialog(rec) and rec.get("type") == "assistant" and bool(S._text(rec).strip())

    path = io.session_file()
    return next((S._text(r) for r in reversed(S.read_tail_with(path, has_text) if path else []) if has_text(r)), "")


def drive(cfg: C.Config, jid: str, io: Optional[JobIO] = None) -> dict:
    """The driver: first turn, watchdog, verification, outcome. Returns the outcome. A crash still
    writes an outcome (``crashed``, with the traceback tail) and runs the notify command: an
    unattended job must never end in silence."""
    job = load_job(cfg, jid)
    io = io or JobIO(cfg, job)
    d = io.d
    dog = W.Watchdog(io, resume_prompt(jid), lim=limits(cfg))
    # the turn an earlier driver of this job ran is our own too: without this, a resumed job waits
    # until its own transcript looks old, because a fresh one may mean that somebody else is writing
    dog.c.own_last_uuid, dog.c.own_ended_at = job.get("own_turn") or ("", None)
    mk = None
    try:
        result, reason, problems, commits = _watch_and_verify(cfg, job, io, dog)
        mk = read_marker(d)
    except Exception:                                     # noqa: BLE001 - reported, never swallowed
        import traceback
        result, reason, commits = CRASHED, "the driver crashed", 0
        problems = [traceback.format_exc()[-2000:]]
        io.log("crashed", error=problems[0][-300:])
    if dog.c.own_last_uuid:
        job["own_turn"] = [dog.c.own_last_uuid, dog.c.own_ended_at]
        save_job(cfg, job)
    outcome = {"id": jid, "result": result, "reason": reason, "problems": problems, "commits": commits,
               "branch": job["branch"], "worktree": job["worktree"], "marker": mk[1] if mk else "",
               "rounds": dog.c.rounds, "report": _safe_report(io)[-8000:],
               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    with open(os.path.join(d, "outcome.json"), "w", encoding="utf-8") as f:
        json.dump(outcome, f, indent=2, ensure_ascii=False)
    io.log("outcome", result=result, problems=problems, commits=commits)
    notify = shlex.split(cfg.str("HARNESS_DISPATCH_NOTIFY_CMD"))
    if notify:
        try:
            subprocess.run(notify + [os.path.join(d, "outcome.json")], timeout=120, capture_output=True)
        except (OSError, subprocess.SubprocessError) as e:
            io.log("notify_failed", error=str(e))
    return outcome


def _safe_report(io) -> str:
    try:
        return last_report(io)
    except Exception:                                     # noqa: BLE001 - the outcome matters more
        return ""


def _watch_and_verify(cfg: C.Config, job: dict, io, dog: W.Watchdog):
    jid, d = job["id"], io.d
    if not job.get("started"):
        with open(os.path.join(d, "task.md"), encoding="utf-8") as f:
            prompt = f.read() + finish_instructions(jid, job["worktree"], job["branch"])
        job["started"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        save_job(cfg, job)
        io.log("first_turn", agent=job.get("agent") or "")
        rc = io.first_turn(prompt)
        st, path = io.state()
        dog.c.own_ended_at, dog.c.own_last_uuid = io.wall(), st.uuid       # the driver's own turn
        io.log("first_turn_end", rc=rc)
        if rc in (RC_TIMEOUT, RC_SPAWN_FAILED) and path is None and not read_marker(d):
            write_marker(d, W.BLOCKED, "the first turn %s and left no transcript (rc=%d); see the run-*.json "
                         "files of the job" % ("timed out" if rc == RC_TIMEOUT else "could not start", rc))
    kick_file = os.path.join(d, "kick")
    if os.path.exists(kick_file):
        with open(kick_file, encoding="utf-8") as f:
            dog.kick = f.read().strip() or "resumed by a person"
        os.remove(kick_file)
    repairs = 0
    while True:
        reason = dog.run()
        mk = read_marker(d)
        if not mk or mk[0] != W.DONE:
            result, problems, commits = (mk[0] if mk else "stopped"), [], 0
            break
        result, problems, commits = inspect_worktree(job)
        if result != UNVERIFIED or repairs >= MAX_REPAIRS or CANNOT_READ in problems:
            break                                     # a state nobody can read is not the session's to repair
        repairs += 1
        os.remove(os.path.join(d, W.DONE))
        dog.kick = "repair: you ran done, but %s. Fix that, then run done again." % "; ".join(problems)
        io.log("repair", round=repairs, problems=problems)
    return result, reason, problems, commits


# ── commands ─────────────────────────────────────────────────────────────────────────────────
def new_id(now: Optional[datetime] = None) -> str:
    return "%s-%s" % ((now or datetime.now()).strftime("%Y%m%d-%H%M%S"), secrets.token_hex(2))


def create(cfg: C.Config, *, repo: str, task: str, agent: str = "", base: str = "HEAD", jid: str = "") -> dict:
    repo = _git(repo, "rev-parse", "--show-toplevel").stdout.strip()
    if not repo:
        raise ValueError("not a git repository")
    jid = jid or new_id()
    d = job_dir(cfg, jid)
    os.makedirs(d)
    base_sha = _git(repo, "rev-parse", "--verify", base + "^{commit}").stdout.strip()
    if not base_sha:
        raise ValueError("base %r is not a commit" % base)
    branch = "%s/%s" % (cfg.str("HARNESS_DISPATCH_BRANCH_PREFIX").strip("/") or "dispatch", jid)
    root = cfg.path("HARNESS_DISPATCH_WORKTREE_ROOT") or os.path.dirname(repo)
    wt = os.path.join(root, "wt-%s" % jid)
    p = _git(repo, "worktree", "add", "-q", "-b", branch, wt, base_sha)
    if p.returncode != 0:
        raise ValueError("git worktree add failed: %s" % p.stderr.strip()[:300])
    with open(os.path.join(d, "task.md"), "w", encoding="utf-8") as f:
        f.write(task)
    job = {"id": jid, "repo": repo, "worktree": wt, "branch": branch, "base_sha": base_sha, "agent": agent,
           "session_id": str(uuid.uuid4()), "created": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    save_job(cfg, job)
    return job


def spawn_driver(cfg: C.Config, jid: str) -> int:
    d = job_dir(cfg, jid)
    log = open(os.path.join(d, "driver.log"), "a", encoding="utf-8")
    env = C.child_env(drop=cfg.str("HARNESS_AGENT_ENV_DROP").split())   # cwd puts the harness on the path
    p = subprocess.Popen([sys.executable, "-m", "harness", "dispatch", "run", "--id", jid], cwd=_ROOT, stdout=log,
                         stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, start_new_session=True, env=env)
    return p.pid


def driver_running(d: str) -> bool:
    """Does a driver hold this job's ``driver.lock``?"""
    try:
        fh = open(os.path.join(d, "driver.lock"), "a")
    except OSError:
        return False
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        fh.close()                                    # closing releases a lock we took
    return False


def resume(cfg: C.Config, jid: str, note: str) -> Optional[int]:
    """Continue a finished, blocked or stopped job with ``note`` for the session. -> driver pid; None =
    a driver still holds the job. The old outcome is removed: it describes the previous run."""
    d = job_dir(cfg, jid)
    if driver_running(d):
        return None
    clear_markers(d)
    try:
        os.remove(os.path.join(d, "outcome.json"))
    except FileNotFoundError:
        pass
    with open(os.path.join(d, "kick"), "w", encoding="utf-8") as f:
        f.write(note or "resumed by a person")
    return spawn_driver(cfg, jid)


def cmd_run(cfg: C.Config, jid: str) -> int:
    d = job_dir(cfg, jid)
    lock = open(os.path.join(d, "driver.lock"), "w")
    for attempt in range(LOCK_TRIES):                 # a `resume` probe holds the lock for an instant
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if attempt == LOCK_TRIES - 1:
                lock.close()
                print("a driver is already running for %s" % jid)
                return 0
            time.sleep(0.1)
    try:
        out = drive(cfg, jid)
        return 0 if out["result"] in (VERIFIED, NO_CHANGE) else 1
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def status(cfg: C.Config, jid: str = "") -> List[dict]:
    root = jobs_root(cfg)
    ids = [jid] if jid else sorted(os.listdir(root)) if os.path.isdir(root) else []
    rows = []
    for i in ids:
        try:
            job = load_job(cfg, i)
        except (OSError, ValueError):
            continue
        d = job_dir(cfg, i)
        mk = read_marker(d)
        try:
            with open(os.path.join(d, "outcome.json"), encoding="utf-8") as f:
                res = json.load(f).get("result", "")
        except (OSError, ValueError):
            res = ""
        rows.append({"id": i, "branch": job["branch"], "marker": mk[0] if mk else "", "result": res,
                     "worktree": job["worktree"]})
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="harness dispatch", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="op", required=True)
    s = sub.add_parser("start")
    s.add_argument("--repo", default=".")
    g = s.add_mutually_exclusive_group(required=True)
    g.add_argument("--task-file")
    g.add_argument("--task")
    s.add_argument("--agent", default="")
    s.add_argument("--base", default="HEAD")
    s.add_argument("--foreground", action="store_true", help="run the driver in this process")
    for name, opt in (("done", "--note"), ("block", "--reason")):
        x = sub.add_parser(name)
        x.add_argument("--id", required=True)
        x.add_argument(opt, required=True, dest="text")
    for name in ("stop", "run"):
        sub.add_parser(name).add_argument("--id", required=True)
    r = sub.add_parser("resume")
    r.add_argument("--id", required=True)
    r.add_argument("--note", default="")
    st = sub.add_parser("status")
    st.add_argument("--id", default="")
    a = ap.parse_args(argv)
    cfg = C.load()
    try:
        if a.op == "start":
            task = a.task if a.task is not None else open(a.task_file, encoding="utf-8").read()
            job = create(cfg, repo=a.repo, task=task, agent=a.agent, base=a.base)
            print("dispatch %s: worktree %s, branch %s" % (job["id"], job["worktree"], job["branch"]))
            if a.foreground:
                return cmd_run(cfg, job["id"])
            print("driver pid %d (log: %s)" % (spawn_driver(cfg, job["id"]),
                                                os.path.join(job_dir(cfg, job["id"]), "driver.log")))
            return 0
        if a.op == "run":
            return cmd_run(cfg, a.id)
        if a.op == "status":
            for row in status(cfg, a.id):
                print("%(id)s  %(branch)s  marker=%(marker)s result=%(result)s  %(worktree)s" % row)
            return 0
        d = job_dir(cfg, a.id)
        if not os.path.isfile(os.path.join(d, "job.json")):
            sys.stderr.write("no such dispatch job: %s\n" % a.id)
            return 2
        if a.op in ("done", "block"):
            if not a.text.strip():
                sys.stderr.write("%s needs a non-empty text\n" % a.op)
                return 2
            write_marker(d, W.DONE if a.op == "done" else W.BLOCKED, a.text)
            print("%s recorded for %s; end your turn with the report" % (a.op, a.id))
            return 0
        if a.op == "stop":
            write_marker(d, W.STOPPED, "stopped by a person")
            print("stopped %s: the watchdog exits at its next tick, after a turn that is already running "
                  "(up to HARNESS_AGENT_TIMEOUT_S); the worktree stays" % a.id)
            return 0
        if a.op == "resume":
            pid = resume(cfg, a.id, a.note)
            if pid is None:
                sys.stderr.write("a driver is still running for %s (it is watching the session); nothing to "
                                 "resume. To change course: dispatch stop, wait for it to exit, then resume.\n" % a.id)
                return 1
            print("driver pid %d" % pid)
            return 0
        return 2
    except (OSError, ValueError) as e:
        sys.stderr.write("dispatch: %s\n" % e)
        return 2
