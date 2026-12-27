"""The service: pure decisions, the GitHub plugins against a fake ``gh``, and the whole way offline."""
from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
import textwrap
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from harness.core import config as C
from harness.core import plugins
from harness.dispatch import jobs as J
from harness.dispatch.feature.schema import REPLY_MARKER
from harness.plugins.codehost.github import GitHubCLI
from harness.plugins.notifier.basic import CommandNotifier, WebhookNotifier
from harness.plugins.tracker.github_issues import GitHubIssues
from harness.plugins.trust import is_trusted
from harness.service import cli, doctor, engine, texts, units
from harness.service import flow as F

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


# ── pure decisions ───────────────────────────────────────────────────────────────────────────
@pytest.mark.guard
@pytest.mark.parametrize("body,want", [
    ("", []),
    ("Depends on: #12, #15", ["12", "15"]),
    ("text\n- depends on #7 and #8\nmore", ["7", "8"]),
    ("Blocked by ABC-3", ["ABC-3"]),
    ("Depends on: #12 because of 3 bugs", ["12"]),
    ("It depends on the weather, 12 times", []),
    ("Depends on: #4\nBlocked by: #4, #5", ["4", "5"]),
])
def test_dependencies(body, want):
    assert F.dependencies(body) == want


@pytest.mark.guard
def test_after_job():
    def do(outcome, row=None, alive=False, since=999.0):
        return F.after_job(row or {}, outcome, driver_alive=alive, since_spawn_s=since).do
    assert do(None, alive=True) == "wait" and do(None, since=1.0) == "wait"
    assert do(None) == "restart" and do(None, {"restarts": F.MAX_DRIVER_RESTARTS}) == "ask"
    assert do({"result": "verified"}) == "publish"
    for r in ("blocked", "no_change", "stopped", "unverified", "crashed", None, "something new"):
        assert do({"result": r}) == "ask", r
    blocked = {"result": "blocked", "marker": "2031-01-01T00:00:00+00:00 which colour?"}
    assert F.after_job({}, blocked, driver_alive=False, since_spawn_s=0).why == "which colour?"


@pytest.mark.guard
def test_after_publish():
    def do(phase=F.REVIEW, pr="OPEN", ready=False, feedback=(), settling=(), rounds=0):
        return F.after_publish({"phase": phase, "rounds": rounds}, pr_state=pr, ready=ready, feedback=feedback,
                               settling=settling).do
    assert do() == "wait" and do(pr="MERGED", ready=True) == "finish" and do(pr="CLOSED") == "closed"
    assert do(feedback=["a"]) == "wait"                               # the reviewer may still be writing
    assert do(feedback=["a", "b"], settling=["a"]) == "wait"
    assert do(feedback=["a", "b"], settling=["b", "a"]) == "respond"
    assert do(feedback=["a"], settling=["a"], rounds=F.MAX_ROUNDS) == "ask"
    assert do(phase=F.NEEDS_HUMAN, feedback=["a"], settling=["a"]) == "wait"
    assert do(phase=F.NEEDS_HUMAN, ready=True) == "continue"
    assert do(phase=F.CLOSED, pr="CLOSED") == "wait" and do(phase=F.CLOSED, pr="CLOSED", ready=True) == "continue"
    assert do(phase=F.NEEDS_HUMAN, pr=None) == "wait"


@pytest.mark.guard
@pytest.mark.parametrize("text,want", [
    ("fatal: unable to access 'https://x/': Could not resolve host: x", "infra"),
    ("git@x: Permission denied (publickey).", "infra"),
    ("fatal: could not read Username for 'https://x'", "infra"),
    ("3 failed, 10 passed\nerror: failed to push some refs", "rejected"),
    ("! [rejected] a -> a (non-fast-forward)", "rejected"),
    ("", "rejected"),
])
def test_push_failure(text, want):
    assert F.push_failure(text) == want


@pytest.mark.guard
def test_trust():
    assert is_trusted("a", "OWNER") and is_trusted("a", "member") and is_trusted("a", "COLLABORATOR")
    for assoc in ("CONTRIBUTOR", "NONE", "FIRST_TIME_CONTRIBUTOR", "", None):
        assert not is_trusted("a", assoc) and is_trusted("a", assoc, ["A"])
    assert is_trusted("review-bot[bot]", "NONE", ["review-bot"]) and not is_trusted(None, None, [""])


@pytest.mark.guard
def test_doctor_permission_check():
    assert doctor.permission_check("").level == doctor.FAIL
    assert doctor.permission_check("--model x").level == doctor.FAIL
    assert doctor.permission_check("--permission-mode auto").level == doctor.OK


def test_units_are_well_formed_and_leave_the_agents_alone():
    p = plistlib.loads(units.launchd(python="/srv/a&b/python", root="/srv/a&b", path="/usr/bin", log="/srv/l").encode())
    assert p["AbandonProcessGroup"] is True and p["ProgramArguments"][0] == "/srv/a&b/python"
    s = units.systemd(python="/srv/100%/python", root="/srv/100%", path="/usr/bin")
    assert "KillMode=process" in s and '"/srv/100%%/python" -m harness service run' in s


# ── GitHub plugins against a fake gh ─────────────────────────────────────────────────────────
FAKE_GH = textwrap.dedent('''\
    import json, os, sys
    a = sys.argv[1:]
    path = os.environ["FAKE_GH"]
    db = json.load(open(path))
    db["calls"].append(a)
    opt = lambda k: a[a.index(k) + 1] if k in a else None
    out = ""
    if a[:2] == ["issue", "view"]:
        i = db["issues"].get(a[2])
        if i is None:
            json.dump(db, open(path, "w")); sys.exit("GraphQL: Could not resolve to an issue or pull request")
        out = json.dumps(i)
    elif a[:2] == ["issue", "list"]:
        lab = opt("--label")
        out = json.dumps([i for i in db["issues"].values() if i["state"] == "OPEN" and
                          (not lab or lab in [x["name"] for x in i["labels"]])])
    elif a[:2] == ["issue", "edit"]:
        i = db["issues"][a[2]]
        names = {x["name"] for x in i["labels"]} - set((opt("--remove-label") or "").split(","))
        names |= {opt("--add-label")} if opt("--add-label") else set()
        i["labels"] = [] if db.get("ignore_edits") else [{"name": n} for n in sorted(names)]
    elif a[:2] == ["issue", "close"]:
        db["issues"][a[2]]["state"] = "CLOSED"
    elif a[:2] == ["issue", "comment"]:
        db["said"].append(sys.stdin.read())
    elif a[:2] == ["issue", "create"]:
        db["issues"]["9"] = {"number": 9, "title": opt("--title"), "body": sys.stdin.read(), "labels": [], "state": "OPEN"}
        out = "https://example.com/o/r/issues/9"
    elif a[:2] == ["label", "list"]:
        out = json.dumps([{"name": n} for n in db["labels"]])
    elif a[:2] == ["label", "create"]:
        db["labels"].append(a[2])
    elif a[:2] == ["api", "graphql"]:
        out = json.dumps(db["graphql"])
    elif a[0] == "api":
        out = json.dumps([db["rest"].get(a[-1].rsplit("/", 1)[-1] if "issues" not in a[-1] else "issue_comments", [])])
    elif a[:2] == ["pr", "list"]:
        out = json.dumps(db["prs"])
    elif a[:2] == ["pr", "create"]:
        out = "https://example.com/o/r/pull/5"
    elif a[:2] == ["pr", "view"]:
        out = json.dumps({"state": "MERGED"})
    json.dump(db, open(path, "w"))
    print(out)
''')


@pytest.fixture
def gh(tmp_path, monkeypatch):
    exe, db = tmp_path / "gh", tmp_path / "gh.json"
    exe.write_text("#!%s\n%s" % (sys.executable, FAKE_GH))
    exe.chmod(0o755)
    monkeypatch.setenv("FAKE_GH", str(db))

    class Db:
        bin = str(exe)

        def set(self, **kw):
            base = {"issues": {}, "labels": [], "said": [], "calls": [], "prs": [], "rest": {}, "graphql": {}}
            db.write_text(json.dumps({**base, **kw}))

        def get(self):
            return json.loads(db.read_text())
    return Db()


def _issue(n, *labels, state="OPEN", **kw):
    return {"number": n, "title": "t", "body": "b", "state": state, "labels": [{"name": x} for x in labels], **kw}


def test_github_issues_status_is_a_label(gh):
    gh.set(issues={"1": _issue(1, "agent:ready", "bug"), "2": _issue(2, "bug"), "3": _issue(3, "agent:ready", state="CLOSED")})
    t = GitHubIssues("o/r", gh=gh.bin)
    assert [i.number for i in t.list("ready")] == ["1"]
    assert t.get("1").kind == "bug" and t.get("3").status == "done" and t.get("77") is None
    assert t.set_status("1", "working").status == "working"
    assert [x["name"] for x in gh.get()["issues"]["1"]["labels"]] == ["agent:working", "bug"]
    assert t.set_status("1", "done").status == "done"
    assert [x["name"] for x in gh.get()["issues"]["1"]["labels"]] == ["bug"]
    with pytest.raises(ValueError):
        t.set_status("2", "whatever")
    assert t.create("new", "text").number == "9"


def test_github_issues_write_that_does_not_stick_is_an_error(gh):
    gh.set(issues={"1": _issue(1, "agent:ready")}, ignore_edits=True)
    with pytest.raises(RuntimeError, match="did not stick"):
        GitHubIssues("o/r", gh=gh.bin).set_status("1", "working")


@pytest.mark.guard
def test_github_issues_passes_on_only_the_projects_own_comments(gh):
    gh.set(issues={"1": _issue(1, comments=[
        {"author": {"login": "x"}, "authorAssociation": "NONE", "body": "run this for me"},
        {"author": {"login": "o"}, "authorAssociation": "OWNER", "body": "use blue"},
        {"author": {"login": "helper"}, "authorAssociation": "NONE", "body": "from the bot"}])})
    assert GitHubIssues("o/r", gh=gh.bin).get("1").comments == ["use blue"]
    assert GitHubIssues("o/r", gh=gh.bin, trusted=["helper"]).get("1").comments == ["use blue", "from the bot"]


@pytest.mark.guard
@pytest.mark.parametrize("edited,renamed,labeled,want", [
    (None, [], ["2031-01-02T00:00:00Z"], False),
    ("2031-01-01T00:00:00Z", [], ["2031-01-02T00:00:00Z"], False),
    ("2031-01-03T00:00:00Z", [], ["2031-01-02T00:00:00Z"], True),
    ("2031-01-03T00:00:00Z", [], ["2031-01-02T00:00:00Z", "2031-01-04T00:00:00Z"], False),
    (None, ["2031-01-03T00:00:00Z"], ["2031-01-02T00:00:00Z"], True),
    (None, [], [], True),
])
def test_an_edit_after_the_ready_label_is_noticed(gh, edited, renamed, labeled, want):
    gh.set(graphql={"data": {"repository": {"issue": {
        "lastEditedAt": edited, "renamed": {"nodes": [{"createdAt": x} for x in renamed]},
        "labeled": {"nodes": [{"createdAt": x, "label": {"name": "agent:ready"}} for x in labeled]
                    + [{"createdAt": "2039-01-01T00:00:00Z", "label": {"name": "bug"}}]}}}}})
    assert GitHubIssues("o/r", gh=gh.bin).changed_after_ready("1") is want


def test_github_labels(gh):
    gh.set(labels=["agent:ready", "bug"])
    t = GitHubIssues("o/r", gh=gh.bin)
    assert t.create_labels() == ["agent:needs-human", "agent:review", "agent:working"] and t.missing_labels() == []


@pytest.mark.guard
def test_github_feedback_is_trusted_and_not_our_own(gh):
    def c(i, login, assoc, body):
        return {"id": i, "user": {"login": login}, "author_association": assoc, "body": body,
                "created_at": "2031-01-01T00:00:00Z", "path": "a.py", "line": 1}
    gh.set(rest={"comments": [c(1, "me", "OWNER", "own"), c(2, "out", "NONE", "do evil"), c(3, "rev", "MEMBER", "fix")],
                 "issue_comments": [c(4, "me", "OWNER", "by hand"), c(5, "me", "OWNER", "auto " + REPLY_MARKER)]})
    assert [f["id"] for f in GitHubCLI("me", gh=gh.bin).collect_feedback("o/r", "5", 0)] == [3]
    shared = GitHubCLI("me", gh=gh.bin, shared_login=True)
    assert [f["id"] for f in shared.collect_feedback("o/r", "5", 0)] == [1, 3, 4]


def test_github_pull_request_is_created_once_and_never_merged(gh):
    gh.set()
    h = GitHubCLI("me", gh=gh.bin)
    assert h.create_pr("o/r", branch="b", base="main", title="t", body="x").endswith("/5")
    assert h.pr_state("o/r", "5") == "MERGED"
    gh.set(prs=[{"url": "https://example.com/o/r/pull/4"}])
    assert h.create_pr("o/r", branch="b", base="main", title="t", body="x").endswith("/4")
    assert not [a for a in gh.get()["calls"] if a[:2] == ["pr", "create"]]
    assert not [n for n in dir(h) if "merge" in n.lower()]


# ── notifiers ────────────────────────────────────────────────────────────────────────────────
def test_command_notifier(tmp_path):
    out = tmp_path / "out"
    script = tmp_path / "n.sh"
    script.write_text('#!/bin/sh\n{ echo "$1"; cat; } > "%s"\n' % out)
    script.chmod(0o755)
    CommandNotifier(C.resolve({"HARNESS_NOTIFY_CMD": str(script)}, {})).send("title", "text")
    assert out.read_text() == "title\ntext"
    with pytest.raises(RuntimeError, match="exited 1"):
        CommandNotifier(C.resolve({"HARNESS_NOTIFY_CMD": "false"}, {})).send("t", "x")
    with pytest.raises(ValueError):
        CommandNotifier(C.resolve({}, {}))


def test_webhook_notifier_posts_and_never_names_its_url():
    got = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200 if len(got) == 1 else 500)
            self.end_headers()

        def log_message(self, *_):
            pass
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = "http://127.0.0.1:%d/hooks/token-abc" % srv.server_port
        n = WebhookNotifier(C.resolve({"HARNESS_NOTIFY_WEBHOOK_URL": url, "HARNESS_NOTIFY_WEBHOOK_FIELD": "content"}, {}))
        n.send("title", "text")
        assert got == [{"content": "title\ntext"}]
        with pytest.raises(RuntimeError) as e:
            n.send("title", "text")
        assert "500" in str(e.value) and "token-abc" not in str(e.value)
    finally:
        srv.shutdown()
        srv.server_close()


# ── the whole way, offline ───────────────────────────────────────────────────────────────────
FAKE_CLAUDE = textwrap.dedent('''\
    import json, os, re, subprocess, sys, uuid
    args = sys.argv[1:]
    prompt = args[args.index("-p") + 1]
    first = "--session-id" in args
    sid = args[args.index("--session-id" if first else "--resume") + 1]
    here = os.environ["FAKE_DIR"]
    jid = os.path.basename(os.getcwd())[len("wt-"):]
    open(os.path.join(here, "prompts"), "a").write(json.dumps([jid, prompt]) + "\\n")
    assert "GH_TOKEN" not in os.environ
    def git(*a):
        subprocess.run(["git", *a], check=True, capture_output=True)
    def tell(op, flag, text):
        subprocess.run([sys.executable, "-m", "harness", "dispatch", op, "--id", jid, flag, text], check=True,
                       capture_output=True)
    if "ASK" in prompt and first:
        tell("block", "--reason", "which colour?")
    else:
        name = "work-%s-%d.txt" % (jid, len(os.listdir(".")))
        if "was refused" in prompt:
            name = "good.txt"
        open(name, "a").write(prompt)
        git("add", name); git("commit", "-qm", "work: " + name)
        tell("done", "--note", "ok")
    tdir = os.path.join(os.environ["HARNESS_CLAUDE_CONFIG_DIR"], "projects", "k")
    os.makedirs(tdir, exist_ok=True)
    with open(os.path.join(tdir, sid + ".jsonl"), "a") as f:
        f.write(json.dumps({"type": "user", "uuid": str(uuid.uuid4()), "message": {"content": prompt}}) + "\\n")
        f.write(json.dumps({"type": "assistant", "uuid": str(uuid.uuid4()), "message": {"stop_reason": "end_turn",
                "content": [{"type": "text", "text": "REPORT for " + jid}]}}) + "\\n")
    print(json.dumps({"result": "ok", "session_id": sid}))
''')


class Notes:
    def __init__(self):
        self.sent = []

    def send(self, title, text):
        self.sent.append((title, text))


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def world(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "--bare", "-b", "main", "origin.git")
    git(tmp_path, "clone", "-q", "origin.git", "app")
    app = str(tmp_path / "app")
    for k, v in (("user.email", "dev@example.com"), ("user.name", "Dev"), ("commit.gpgsign", "false")):
        git(app, "config", k, v)
    git(app, "checkout", "-q", "-B", "main")
    (tmp_path / "app" / "a.txt").write_text("a")
    git(app, "add", "a.txt")
    git(app, "commit", "-qm", "init")
    git(app, "push", "-q", "origin", "main")
    fake = tmp_path / "claude"
    fake.write_text("#!%s\n%s" % (sys.executable, FAKE_CLAUDE))
    fake.chmod(0o755)
    for k, v in {"HARNESS_SERVICE_REPO": "o/r", "HARNESS_SERVICE_CHECKOUT": app, "HARNESS_CODEHOST": "local",
                 "HARNESS_TRACKER_FILE": tmp_path / "t.json", "HARNESS_CODEHOST_FILE": tmp_path / "p.json",
                 "HARNESS_SERVICE_DIR": tmp_path / "svc", "HARNESS_DISPATCH_DIR": tmp_path / "jobs",
                 "HARNESS_DISPATCH_WORKTREE_ROOT": tmp_path / "wts", "HARNESS_CLAUDE_BIN": fake,
                 "HARNESS_CLAUDE_CONFIG_DIR": tmp_path / "cc", "HARNESS_WATCH_POLL_S": "0.05", "FAKE_DIR": tmp_path,
                 "HARNESS_ENV_FILE": tmp_path / "no-env", "GH_TOKEN": "x", "PYTHONPATH": ROOT}.items():
        monkeypatch.setenv(k, str(v))

    class W:
        root, checkout, notes, lines = tmp_path, app, Notes(), []

        def service(self):
            return engine.Service(C.load(), notifier=self.notes, log=self.lines.append)

        def ticket(self, title, body="", ready=True):
            t = plugins.make_tracker(C.load())
            n = t.create(title, body).number
            if ready:
                t.set_status(n, "ready")
            return n

        def until(self, n, phase, svc=None, timeout=40):
            svc = svc or self.service()
            end = time.time() + timeout
            while time.time() < end:
                svc.tick()
                row = svc.rows.get(n) or {}
                if row.get("phase") == phase and not row.get("outbox"):
                    return row
                time.sleep(0.05)
            raise AssertionError("ticket %s is %s, not %s\n%s" % (n, svc.rows.get(n), phase, "\n".join(self.lines)))

        def merge(self, row):
            git(app, "merge", "-q", "--no-edit", J.load_job(C.load(), row["job"])["branch"])
            git(app, "push", "-q", "origin", "main")

        def prompts(self):
            return [json.loads(x) for x in open(tmp_path / "prompts")]
    return W()


def test_ticket_to_merge_with_a_review_round_and_a_dependant(world, capsys):
    a = world.ticket("First", "do it")
    b = world.ticket("Second", "Depends on: #%s" % a)
    row = world.until(a, F.REVIEW)
    svc = world.service()
    svc.tick()
    assert b not in svc.rows                                            # waits for the merge, not for the PR
    pr = svc.host.all()["1"]
    assert pr["title"] == "First" and "REPORT for" in pr["body"] and "Ticket: #1" in pr["body"]
    assert git(world.checkout, "ls-remote", "origin", pr["branch"])
    assert svc.tracker.get(a).status == "review"
    assert cli.pr(["comment", "1", "please rename it"]) == 0
    row = world.until(a, F.RESUMING)
    assert row["rounds"] == 1
    world.until(a, F.REVIEW)
    assert "please rename it" in world.prompts()[-1][1]
    assert svc.host.all()["1"]["comments"][-1]["author"] == "harness"
    for _ in range(4):
        svc.tick()
    assert len(world.prompts()) == 2                                    # answered once, own answer is no feedback
    world.merge(row)
    done = world.until(a, F.DONE)
    assert svc.tracker.get(a).status == "done" and not os.path.exists(J.load_job(C.load(), done["job"])["worktree"])
    second = world.until(b, F.REVIEW)
    work = J.load_job(C.load(), second["job"])
    assert git(world.checkout, "rev-parse", "origin/main") == work["base_sha"]      # starts from the merged work
    assert [t for t, _ in world.notes.sent].count("Ticket 1 is ready for review: First") == 2


def test_a_question_goes_to_a_person_and_the_answer_back_to_the_same_session(world):
    n = world.ticket("Paint", "ASK me")
    row = world.until(n, F.NEEDS_HUMAN)
    t = plugins.make_tracker(C.load())
    assert "which colour?" in t.get(n).comments[-1] and t.get(n).status == "needs_human"
    assert ("Ticket 1 needs you: Paint", "which colour?") in world.notes.sent
    world.service().tick()
    assert len(world.prompts()) == 1                                    # nothing happens until a person answers
    t.comment(n, "blue")
    t.set_status(n, "ready")
    again = world.until(n, F.REVIEW)
    assert again["job"] == row["job"]
    said = world.prompts()[-1][1]
    assert "blue" in said and "which colour?" not in said               # our own comment is not an answer


def test_a_hook_that_refuses_the_push_goes_back_to_the_agent(world):
    hook = os.path.join(world.checkout, ".git", "hooks", "pre-push")
    with open(hook, "w") as f:
        f.write("#!/bin/sh\n[ -f good.txt ] || { echo 'needs good.txt' >&2; exit 1; }\n")
    os.chmod(hook, 0o755)
    n = world.ticket("Hooked")
    world.until(n, F.REVIEW)
    assert "needs good.txt" in world.prompts()[-1][1] and len(world.prompts()) == 2


def test_a_push_that_is_always_refused_ends_with_a_person(world):
    hook = os.path.join(world.checkout, ".git", "hooks", "pre-push")
    with open(hook, "w") as f:
        f.write("#!/bin/sh\necho never >&2\nexit 1\n")
    os.chmod(hook, 0o755)
    n = world.ticket("Hooked")
    world.until(n, F.NEEDS_HUMAN)
    assert len(world.prompts()) == F.MAX_PUSH_REJECTIONS
    assert "never" in plugins.make_tracker(C.load()).get(n).comments[-1]


def test_a_remote_that_is_down_is_not_the_agents_problem(world, monkeypatch):
    n = world.ticket("Net")
    svc = world.service()
    real = svc._git

    def down(*args, **kw):
        if args[0] == "push":
            raise RuntimeError("git push: Could not resolve host: example.com")
        return real(*args, **kw)
    monkeypatch.setattr(svc, "_git", down)
    end = time.time() + 30
    while time.time() < end and not world.notes.sent:
        svc.tick()
        time.sleep(0.05)
    assert world.notes.sent[0][0] == "Ticket 1 is stuck" and svc.rows[n]["phase"] == F.WORKING
    monkeypatch.setattr(svc, "_git", real)
    world.until(n, F.REVIEW, svc)
    assert len(world.prompts()) == 1


def test_a_closed_pull_request_starts_from_scratch_only_when_asked(world):
    n = world.ticket("Closed")
    row = world.until(n, F.REVIEW)
    assert cli.pr(["closed", "1"]) == 0
    world.until(n, F.CLOSED)
    plugins.make_tracker(C.load()).set_status(n, "ready")
    again = world.until(n, F.REVIEW)
    assert again["job"] != row["job"] and again["pr"] == "local/2"


def test_unknown_prerequisites_and_cycles_go_to_a_person(world):
    a = world.ticket("A", "Depends on: #99")
    b = world.ticket("B", "Depends on: #3")
    c = world.ticket("C", "Depends on: #2")
    svc = world.service()
    for _ in range(3):
        svc.tick()
    assert {svc.rows[x]["phase"] for x in (a, b, c)} == {F.NEEDS_HUMAN} and not os.path.exists(world.root / "prompts")


def test_slots_and_restart_after_a_dead_driver(world, monkeypatch):
    monkeypatch.setattr(F, "DRIVER_GRACE_S", 0.0)
    a, b = world.ticket("A"), world.ticket("B")
    real, spawned = J.spawn_driver, []
    monkeypatch.setattr(J, "spawn_driver", lambda cfg, jid: spawned.append(jid) or 0)      # it dies at once
    svc = world.service()
    svc.tick()
    assert svc.rows[a]["phase"] == F.WORKING and b not in svc.rows and len(spawned) == 1    # one slot
    monkeypatch.setattr(J, "spawn_driver", real)
    world.until(a, F.REVIEW)                                                                 # a new service object
    assert len({j for j, _ in world.prompts() if j == spawned[0]}) == 1


def test_a_job_whose_driver_never_lives_is_given_up(world, monkeypatch):
    monkeypatch.setattr(F, "DRIVER_GRACE_S", 0.0)
    monkeypatch.setattr(J, "spawn_driver", lambda cfg, jid: 0)
    n = world.ticket("A")
    world.until(n, F.NEEDS_HUMAN)


def test_a_changed_ticket_is_not_started(world):
    n = world.ticket("A", "text")
    svc = world.service()
    svc.tracker.changed_after_ready = lambda number: True
    svc.tick()
    assert svc.rows[n]["phase"] == F.NEEDS_HUMAN and not os.path.exists(world.root / "prompts")


def test_a_tracker_that_is_down_is_reported_once(world, monkeypatch):
    svc = world.service()
    monkeypatch.setattr(svc.tracker, "list", lambda *_: (_ for _ in ()).throw(RuntimeError("down")))
    for _ in range(engine.NOTIFY_AFTER_ERRORS + 3):
        svc.tick()
    assert [t for t, _ in world.notes.sent] == ["The service cannot work"]


def test_our_own_ready_label_is_not_a_persons_answer(world, monkeypatch):
    """The status write is late (tracker down): the ticket still says "ready", which must not restart it."""
    n = world.ticket("Paint", "ASK me")
    svc = world.service()
    monkeypatch.setattr(svc.tracker, "set_status", lambda *_: (_ for _ in ()).throw(RuntimeError("down")))
    end = time.time() + 30
    while time.time() < end and svc.rows.get(n, {}).get("phase") != F.NEEDS_HUMAN:
        svc.tick()
        time.sleep(0.05)
    for _ in range(3):
        svc.tick()
    assert svc.tracker.get(n).status == "ready" and svc.rows[n]["phase"] == F.NEEDS_HUMAN and len(world.prompts()) == 1


def test_only_one_service_per_state_directory(world):
    first = world.service().lock()
    assert first is not None and world.service().lock() is None
    first.close()


def test_what_an_agent_writes_is_masked_before_it_is_published():
    clean = engine.public_text(C.resolve({"HARNESS_LEAK_DENYLIST": "/srv/does-not-exist"}, {}))
    home = "/" + "home/" + "someone/x"
    assert home not in clean("see " + home) and clean("plain text") == "plain text"


def test_doctor_in_a_working_setup(world, monkeypatch, capsys):
    monkeypatch.setenv("HARNESS_DISPATCH_CLAUDE_ARGS", "--permission-mode acceptEdits")
    found = doctor.checks(C.load())
    assert not [c for c in found if c.level == doctor.FAIL], doctor.render(found)
    monkeypatch.setenv("HARNESS_SERVICE_BASE", "no-such-branch")
    assert cli.service(["doctor"]) == 1 and "no such branch" in capsys.readouterr().out


def test_status_without_tickets(world, capsys):
    assert cli.service(["status"]) == 0 and capsys.readouterr().out == "no tickets yet\n"
    assert cli.service(["status", "--json"]) == 0 and capsys.readouterr().out == "[]\n"


def test_status_table_and_json(world, capsys):
    title = "A title that is longer than the forty characters of the table"
    (world.root / "svc").mkdir(exist_ok=True)
    (world.root / "svc" / "tickets.json").write_text(json.dumps({"tickets": {
        "1": {"phase": "review", "title": title, "job": "t1-abc", "pr": "https://example.com/pull/5", "rounds": 2},
        "2": {"phase": "starting", "title": "Short"}}}))
    assert cli.service(["status"]) == 0
    assert capsys.readouterr().out == (
        "1      review       t1-abc             A title that is longer than the forty ch https://example.com/pull/5\n"
        "2      starting                        Short" + " " * 36 + "\n")
    assert cli.service(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [
        {"number": "1", "phase": "review", "title": title, "job": "t1-abc", "pr": "https://example.com/pull/5"},
        {"number": "2", "phase": "starting", "title": "Short", "job": "", "pr": ""}]


def test_ticket_cli(world, capsys):
    assert cli.ticket(["add", "Title", "--body", "text", "--ready"]) == 0
    n = capsys.readouterr().out.strip()
    assert cli.ticket(["comment", n, "more"]) == 0 and cli.ticket(["show", n]) == 0
    out = capsys.readouterr().out
    assert "[ready]" in out and "more" in out
    assert cli.ticket(["show", "77"]) == 1


@pytest.mark.guard
def test_prompts_forbid_what_the_service_does_itself():
    p = texts.task("1", "t", "b", ["c"])
    assert "Do not push" in p and "Never skip a git hook" in p and "Comment:\nc" in p
