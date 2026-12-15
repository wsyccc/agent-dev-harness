"""Push gates migrated in one block: failure classification, push holds, branch check, the
test-first push and the reaper of killed test worktrees."""
import io
import json
import os
import subprocess
import sys
import tempfile
import time

import pytest

from harness.prepush import branchcheck as B
from harness.prepush import holdcli as HC
from harness.prepush import holds as H
from harness.prepush import probetree as PT
from harness.prepush import pushfailure as F
from harness.prepush import run as P
from harness.prepush import testfirst as TF

ZERO = "0" * 40


# ── pushfailure ──────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("rc,err,kind", [
    (0, "", F.KIND_OK),
    (141, "", F.KIND_REMOTE_CLOSED),
    (-13, "", F.KIND_REMOTE_CLOSED),
    (1, "Connection to host closed by remote host.", F.KIND_REMOTE_CLOSED),
    (1, " ! [rejected] main -> main (fetch first)", F.KIND_REF_RACE),
    (141, " ! [rejected] main -> main (non-fast-forward)", F.KIND_REF_RACE),   # the remote answered: a race
    (1, "pre-push: tests FAILED", F.KIND_OTHER),
    ("x", "", F.KIND_OTHER),
])
def test_classify(rc, err, kind):
    assert F.classify(rc, err) == kind


def test_push_argument_helpers():
    assert F.wants_help(["origin", "main", "--help"]) and not F.wants_help(["origin"])
    assert F.source_rev(["origin", "+feat:main"]) == "feat"
    assert F.source_rev(["origin"]) == "HEAD" and F.source_rev(["origin", "a", "b"]) == "HEAD"
    assert F.source_rev(["origin", ":gone"]) == ""
    assert F.dest_branch(["origin", "HEAD:refs/heads/main"], "feat") == "main"
    assert F.dest_branch(["origin", "x"], "feat") == "x"
    assert F.dest_branch(["origin"], "feat") == "feat"
    assert F.dest_branch(["origin", "a", "b"], "feat") == ""


def test_remote_verdict():
    have = {"a", "b"}.__contains__

    def anc(x, y):
        return {("a", "b"): True, ("b", "a"): False}.get((x, y))
    assert F.remote_verdict(None, "b", have_object=have, is_ancestor=anc) == F.REMOTE_UNKNOWN
    assert F.remote_verdict("", "b", have_object=have, is_ancestor=anc) == F.REMOTE_OK      # new branch
    assert F.remote_verdict("a", "b", have_object=have, is_ancestor=anc) == F.REMOTE_OK
    assert F.remote_verdict("b", "a", have_object=have, is_ancestor=anc) == F.REMOTE_AHEAD
    assert F.remote_verdict("zz", "a", have_object=have, is_ancestor=anc) == F.REMOTE_AHEAD  # not even local
    assert F.remote_verdict("a", "c", have_object=have, is_ancestor=anc) == F.REMOTE_UNKNOWN


def test_advice_never_suggests_skipping_and_replays_rejections():
    for kind in (F.KIND_REMOTE_CLOSED, F.KIND_REF_RACE, F.KIND_OTHER):
        text = F.advice(kind, remote="origin", branch="main", receipt_ready=True)
        assert text and "no-" + "verify" not in text
    assert "merge" in F.advice(F.KIND_REF_RACE, remote="origin", branch="main", receipt_ready=True)
    log = "....\n[100%]\nTo example.com:r.git\n ! [rejected] main -> main (fetch first)\nerror: failed to push\n"
    assert F.rejection_lines(log) == [" ! [rejected] main -> main (fetch first)", "error: failed to push"]


# ── holds (pure) ─────────────────────────────────────────────────────────────────────────────
def chain_anc(order):
    """is_ancestor over a linear history ``order`` (old -> new)."""
    pos = {s: i for i, s in enumerate(order)}

    def f(a, b):
        if a not in pos or b not in pos:
            return None
        return pos[a] <= pos[b]
    return f


def hold(sha, op=H.OP_HOLD):
    return {"op": op, "sha": sha, "by": "a", "reason": "owner asked to wait for review"}


def test_ledger_last_record_wins_and_bad_lines_are_reported():
    text = "\n".join(json.dumps(r) for r in (hold("c2"), hold("c2", H.OP_RELEASE), hold("c3"))) + "\nnot json\n"
    records, bad = H.parse_ledger(text)
    assert list(H.active_holds(records)) == ["c3"] and bad == [(4, "not json")]
    assert [r["op"] for r in H.history(records, "c2")] == ["hold", "release"]


def test_reason_must_mean_something():
    assert not H.reason_ok("") and not H.reason_ok("tbd") and not H.reason_ok("short")
    assert H.reason_ok("waiting for the owner's review") and H.reason_ok("等待评审结果")


def test_decide_blocks_only_what_this_push_sends_anew():
    anc = chain_anc(["c1", "c2", "c3", "c4"])
    holds = {"c2": hold("c2")}
    exists = {"c1", "c2", "c3", "c4"}.__contains__
    new_branch = [("refs/heads/f", "c4", "refs/heads/f", ZERO)]
    assert [b[0] for b in H.decide(holds, new_branch, exists=exists, is_ancestor=anc)["blocked"]] == ["c2"]
    already = [("refs/heads/f", "c4", "refs/heads/f", "c3")]           # remote already has c2
    assert H.decide(holds, already, exists=exists, is_ancestor=anc)["blocked"] == []
    before = [("refs/heads/f", "c1", "refs/heads/f", ZERO)]            # pushing up to c1 only
    assert H.decide(holds, before, exists=exists, is_ancestor=anc)["blocked"] == []
    gone = H.decide({"zz": hold("zz")}, new_branch, exists=lambda s: False, is_ancestor=anc)
    assert gone["stale"] and not gone["blocked"]
    unknown = H.decide({"c2": hold("c2")}, new_branch, exists=exists, is_ancestor=lambda a, b: None)
    assert unknown["undecidable"]


def test_safe_tip_respects_every_hold():
    anc = chain_anc(["c1", "c2", "c3", "c4"])
    assert H.safe_push_tip(["c1", "c2", "c3", "c4"], ["c3", "c2"], anc) == "c1"
    assert H.safe_push_tip(["c2", "c3"], ["c2"], anc) is None
    assert H.safe_push_tip(["c1", "c2"], [], anc) == "c2"


# ── holds against a real repository ──────────────────────────────────────────────────────────
def g(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def make_repo(path, commits=3, prepush=None):
    os.makedirs(path)
    g(path, "init", "-q", "-b", "main")
    for k, v in (("user.email", "dev@example.com"), ("user.name", "Dev"), ("commit.gpgsign", "false")):
        g(path, "config", k, v)
    if prepush is not None:
        os.makedirs(os.path.join(path, ".harness"))
        with open(os.path.join(path, ".harness", "prepush.json"), "w") as f:
            json.dump(prepush, f)
    shas = []
    for i in range(commits):
        with open(os.path.join(path, "f%d.txt" % i), "w") as f:
            f.write("x%d" % i)
        paths = ["f%d.txt" % i] + ([".harness"] if prepush is not None and i == 0 else [])
        g(path, "add", "--", *paths)
        g(path, "commit", "-qm", "c%d" % i)
        shas.append(g(path, "rev-parse", "HEAD"))
    return shas


def test_hold_cli_and_gate(tmp_path, capsys):
    r = str(tmp_path / "r")
    c0, c1, c2 = make_repo(r)
    assert HC.main(["--repo", r, "add", c1, "--reason", "tbd"]) == 2                # placeholder reason
    assert HC.main(["--repo", r, "add", c1, "--reason", "waiting for the owner's review"]) == 0
    refs = "refs/heads/main %s refs/heads/main %s\n" % (c2, ZERO)
    assert HC.gate(r, refs, "origin") == 1
    err = capsys.readouterr().err
    assert c1[:12] in err and "waiting for the owner's review" in err and c0[:12] in err   # safe tip = c0
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (c2, c1), "origin") == 0   # remote has it
    assert HC.main(["--repo", r, "release", c1, "--reason", "review done, owner approved"]) == 0
    assert HC.gate(r, refs, "origin") == 0
    with open(H.ledger_path(os.path.join(r, ".git")), "a") as f:
        f.write("{broken\n")
    assert HC.gate(r, refs, "origin") == 1                                            # fail closed


def test_a_rewritten_held_commit_is_still_blocked(tmp_path, capsys):
    """amend / rebase / cherry-pick give the held change a new sha; its patch id still matches."""
    r = str(tmp_path / "r")
    c0, _c1, c2 = make_repo(r)
    assert HC.main(["--repo", r, "add", c2, "--reason", "waiting for the owner's review"]) == 0
    g(r, "commit", "--amend", "-qm", "c2 reworded")
    new = g(r, "rev-parse", "HEAD")
    assert new != c2
    capsys.readouterr()
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (new, ZERO), "origin") == 1
    err = capsys.readouterr().err
    assert c2[:12] in err and new[:12] in err and "history rewritten" in err
    g(r, "reset", "-q", "--hard", c0)                                               # the change is gone
    g(r, "reflog", "expire", "--expire=now", "--all")
    g(r, "gc", "-q", "--prune=now")
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (c0, ZERO), "origin") == 0
    assert "no longer matches" in capsys.readouterr().err                           # stale, reported
    assert HC.main(["--repo", r, "release", c2[:10], "--reason", "the change was dropped for good"]) == 0
    assert H.active_holds(H.parse_ledger(open(H.ledger_path(os.path.join(r, ".git"))).read())[0]) == {}


def _amend_held_tip(tmp_path, *, legacy_record=False):
    r = str(tmp_path / "r")
    _c0, _c1, c2 = make_repo(r)
    if legacy_record:                                 # written before holds carried a patch id
        with open(H.ledger_path(os.path.join(r, ".git")), "a") as f:
            f.write(json.dumps({"op": "hold", "sha": c2, "by": "x", "reason": "waiting for the owner"}) + "\n")
    else:
        assert HC.main(["--repo", r, "add", c2, "--reason", "waiting for the owner's review"]) == 0
    g(r, "commit", "--amend", "-qm", "c2 reworded")
    return r, g(r, "rev-parse", "HEAD")


def test_patch_ids_do_not_depend_on_the_diff_configuration(tmp_path):
    r, new = _amend_held_tip(tmp_path)
    for k, v in (("diff.noprefix", "true"), ("diff.renames", "false"), ("diff.algorithm", "histogram"),
                 ("diff.context", "7")):
        g(r, "config", k, v)
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (new, ZERO), "origin") == 1


def test_patch_ids_ignore_quoting_and_binary_attributes(tmp_path):
    r = str(tmp_path / "r")
    make_repo(r, commits=1)
    with open(os.path.join(r, "naïve.txt"), "w") as f:
        f.write("x\n")
    g(r, "add", "naïve.txt")
    g(r, "commit", "-qm", "non-ascii name")
    held = g(r, "rev-parse", "HEAD")
    assert HC.main(["--repo", r, "add", held, "--reason", "waiting for the owner's review"]) == 0
    g(r, "commit", "--amend", "-qm", "reworded")
    new = g(r, "rev-parse", "HEAD")
    g(r, "config", "core.quotePath", "false")
    with open(os.path.join(r, ".git", "info", "attributes"), "w") as f:
        f.write("*.txt -diff\n")
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (new, ZERO), "origin") == 1


def test_binary_files_neither_crash_a_hold_nor_block_an_unrelated_push(tmp_path):
    r = str(tmp_path / "r")
    make_repo(r, commits=1)
    g(r, "checkout", "-q", "-b", "side")
    with open(os.path.join(r, "s.txt"), "w") as f:
        f.write("s")
    g(r, "add", "s.txt")
    g(r, "commit", "-qm", "side")
    assert HC.main(["--repo", r, "add", "side", "--reason", "held on another branch"]) == 0
    g(r, "checkout", "-q", "main")
    with open(os.path.join(r, "img.bin"), "wb") as f:
        f.write(bytes([0x89, 0x50, 0xff, 0xfe, 0x00, 0xc3, 0x28]) * 20)
    g(r, "add", "img.bin")
    g(r, "commit", "-qm", "binary")
    head = g(r, "rev-parse", "HEAD")
    assert HC.main(["--repo", r, "add", head, "--reason", "a binary change, held too"]) == 0
    assert HC.main(["--repo", r, "release", head, "--reason", "it may go after all, fine"]) == 0
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (head, ZERO), "origin") == 0


def test_a_root_commit_has_a_patch_id(tmp_path):
    r = str(tmp_path / "r")
    (c0,) = make_repo(r, commits=1)
    assert HC.commit_patch_id(r, c0) != ""


def test_a_merge_has_no_patch_id(tmp_path):
    r = str(tmp_path / "r")
    make_repo(r, commits=1)
    g(r, "checkout", "-q", "-b", "side")
    with open(os.path.join(r, "s.txt"), "w") as f:
        f.write("s")
    g(r, "add", "s.txt")
    g(r, "commit", "-qm", "side")
    g(r, "checkout", "-q", "main")
    g(r, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    assert HC.commit_patch_id(r, g(r, "rev-parse", "HEAD")) == ""
    assert HC.commit_patch_id(r, g(r, "rev-parse", "side")) != ""


def test_a_range_too_large_for_patch_ids_blocks(tmp_path, monkeypatch, capsys):
    r, new = _amend_held_tip(tmp_path)
    monkeypatch.setattr(HC, "PATCH_ID_MAX_COMMITS", 2)
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (new, ZERO), "origin") == 1
    assert "cannot compute" in capsys.readouterr().err


def test_a_hold_recorded_without_a_patch_id_still_catches_a_rewrite(tmp_path):
    r, new = _amend_held_tip(tmp_path, legacy_record=True)
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (new, ZERO), "origin") == 1


def test_decide_matches_by_patch_id_and_cannot_tell_blocks():
    holds = {"h": {"op": "hold", "sha": "h", "patch_id": "P"}}
    refs = [("refs/heads/main", "L", "refs/heads/main", ZERO)]
    no_anc = (lambda a, b: False)
    d = H.decide(holds, refs, exists=lambda s: True, is_ancestor=no_anc, patch_ids=lambda l, r: {"P": "n"})
    assert [b[0] for b in d["blocked"]] == ["h"] and d["rewritten"] == {"h": "n"}
    d = H.decide(holds, refs, exists=lambda s: False, is_ancestor=no_anc, patch_ids=lambda l, r: None)
    assert [u[0] for u in d["undecidable"]] == ["h"] and not d["stale"]
    d = H.decide(holds, refs, exists=lambda s: False, is_ancestor=no_anc, patch_ids=lambda l, r: {})
    assert [s[0] for s in d["stale"]] == ["h"] and not d["blocked"]


def test_hold_set_in_a_linked_worktree_stops_a_push_from_the_main_one(tmp_path):
    r = str(tmp_path / "r")
    _c0, c1, c2 = make_repo(r)
    wt = str(tmp_path / "wt")
    g(r, "worktree", "add", "-q", "--detach", wt)
    assert HC.main(["--repo", wt, "add", c1, "--reason", "held from the linked worktree"]) == 0
    assert HC.gate(r, "refs/heads/main %s refs/heads/main %s\n" % (c2, ZERO), "origin") == 1


def test_prepush_main_runs_the_hold_gate_before_tests(tmp_path, monkeypatch):
    r = str(tmp_path / "r")
    cfg = {"full": ["{python}", "-c", "print('full')"], "guard": ["{python}", "-c", "print('g')"], "cheap_globs": []}
    _c0, c1, c2 = make_repo(r, prepush=cfg)
    monkeypatch.chdir(r)
    monkeypatch.setattr(P.leakhook, "gate_push", lambda *a: 0)
    refs = "refs/heads/main %s refs/heads/main %s\n" % (c2, ZERO)
    monkeypatch.setattr(sys, "stdin", io.StringIO(refs))
    assert P.main(["origin", "unused-url"]) == 0
    assert HC.main(["--repo", r, "add", c1, "--reason", "waiting for the owner's review"]) == 0
    monkeypatch.setattr(sys, "stdin", io.StringIO(refs))
    assert P.main(["origin", "unused-url"]) == 1


# ── branch check ─────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("head,want,kind", [
    ("feature/1", "feature/1", B.OK),
    ("refs/heads/feature/1", "feature/1", B.OK),
    ("main", "feature/1", B.PROTECTED),
    ("main", "main", B.PROTECTED),             # an automated push never pushes a protected branch
    ("", "feature/1", B.DETACHED),
    ("feature/2", "feature/1", B.OTHER),
    (None, "feature/1", B.UNKNOWN),
])
def test_branch_verdict(head, want, kind):
    v = B.verdict(head, want, ["main", "master"])
    assert v.kind == kind and v.may_push == (kind == B.OK) and B.explain(v)


def test_branch_check_reads_the_real_branch(tmp_path):
    r = str(tmp_path / "r")
    make_repo(r, commits=1)
    assert B.current_branch(r) == "main"
    g(r, "checkout", "-q", "--detach")
    assert B.current_branch(r) == ""
    assert B.current_branch(str(tmp_path)) is None


# ── probe-tree reaper ────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("name,status,age,reg,want", [
    ("prepush-123-ab_c", PT.PID_DEAD, 3600, True, PT.REAP),
    ("prepush-123-abc", PT.PID_ALIVE, 3600, True, PT.KEEP),
    ("prepush-123-abc", PT.PID_UNKNOWN, 3600, True, PT.KEEP),
    ("prepush-123-abc", PT.PID_DEAD, 10, True, PT.KEEP),
    ("prepush-123-abc", PT.PID_DEAD, None, True, PT.KEEP),
    ("prepush-123-abc", PT.PID_DEAD, 3600, False, PT.KEEP),
    ("prepush-abc", PT.PID_DEAD, 3600, True, PT.KEEP),
    ("other-123-abc", PT.PID_DEAD, 3600, True, PT.KEEP),
])
def test_reap_verdict(name, status, age, reg, want):
    assert PT.verdict(name, pid_status=status, age_s=age, registered=reg) == want


def test_reap_removes_only_dead_registered_trees(tmp_path):
    r = str(tmp_path / "r")
    make_repo(r, commits=1)
    dead = tempfile.mkdtemp(prefix=PT.tmp_prefix(999999), dir=str(tmp_path))
    live = tempfile.mkdtemp(prefix=PT.tmp_prefix(os.getpid()), dir=str(tmp_path))
    for d in (dead, live):
        g(r, "worktree", "add", "-q", "--detach", os.path.join(d, "tree"))
    removed = PT.reap(r, now=time.time() + 7200,
                      pid_status=lambda pid: PT.PID_DEAD if pid == 999999 else PT.PID_ALIVE)
    assert [os.path.realpath(x) for x in removed] == [os.path.realpath(os.path.join(dead, "tree"))]
    assert not os.path.exists(dead) and os.path.isdir(os.path.join(live, "tree"))
    assert PT.reap(str(tmp_path / "nope")) == []                                    # never raises


# ── test-first push ──────────────────────────────────────────────────────────────────────────
@pytest.fixture
def pushable(tmp_path):
    remote = str(tmp_path / "remote.git")
    g(str(tmp_path), "init", "-q", "--bare", "-b", "main", remote)
    r = str(tmp_path / "r")
    cfg = {"full": ["{python}", "-c", "import sys; sys.exit(int(open('verdict').read()))"],
           "guard": ["{python}", "-c", "print('guard')"], "cheap_globs": ["docs/**"]}
    make_repo(r, commits=1, prepush=cfg)
    with open(os.path.join(r, "verdict"), "w") as f:
        f.write("0")
    g(r, "add", "verdict")
    g(r, "commit", "-qm", "verdict")
    g(r, "remote", "add", "origin", remote)
    return r, remote


def test_test_output_that_is_not_utf8_does_not_break_the_hook(tmp_path):
    r = str(tmp_path / "r")
    cfg = {"full": ["{python}", "-c", "import sys; sys.stdout.buffer.write(bytes([0xff, 0xfe, 10]))"],
           "guard": ["{python}", "-c", "print('guard')"], "cheap_globs": ["docs/**"]}
    make_repo(r, commits=1, prepush=cfg)
    sha = g(r, "rev-parse", "HEAD")
    assert P.test_one(r, sha, P.load_config(r, sha), os.path.join(r, ".git", "harness-receipts.jsonl")) == 0


def test_test_first_push_runs_full_before_connecting_and_records(pushable, capsys):
    r, remote = pushable
    assert TF.push(r, ["origin", "HEAD:refs/heads/main"]) == 0
    assert g(remote, "rev-parse", "main") == g(r, "rev-parse", "HEAD")
    ledger = os.path.join(r, ".git", "harness-receipts.jsonl")
    assert [json.loads(x)["scope"] for x in open(ledger)] == ["full"]
    assert "running the full suite before connecting" in capsys.readouterr().err


def test_test_first_push_red_pushes_nothing(pushable):
    r, remote = pushable
    with open(os.path.join(r, "verdict"), "w") as f:
        f.write("1")
    g(r, "commit", "-qam", "break")
    assert TF.push(r, ["origin", "HEAD:refs/heads/main"]) == 1
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "main"], cwd=remote).returncode != 0


def test_test_first_push_refuses_when_the_remote_moved_ahead(pushable, tmp_path, capsys):
    r, remote = pushable
    other = str(tmp_path / "other")
    assert TF.push(r, ["origin", "HEAD:refs/heads/main"]) == 0
    g(str(tmp_path), "clone", "-q", remote, other)
    for k, v in (("user.email", "dev@example.com"), ("user.name", "Dev")):
        g(other, "config", k, v)
    with open(os.path.join(other, "o.txt"), "w") as f:
        f.write("o")
    g(other, "add", "o.txt")
    g(other, "commit", "-qm", "other")
    g(other, "push", "-q", "origin", "HEAD:main")
    with open(os.path.join(r, "mine.txt"), "w") as f:
        f.write("m")
    g(r, "add", "mine.txt")
    g(r, "commit", "-qm", "mine")
    capsys.readouterr()
    assert TF.push(r, ["origin", "HEAD:refs/heads/main"]) == 1
    err = capsys.readouterr().err
    assert "has moved past" in err and "running the full suite" not in err and "git merge" in err


def test_test_first_push_refuses_hook_skipping_arguments(pushable, capsys):
    r, remote = pushable
    for bad in ("--no-verify", "--no-ver"):
        assert TF.push(r, [bad, "origin", "HEAD:refs/heads/main"]) == 2
    assert "refused" in capsys.readouterr().err
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "main"], cwd=remote).returncode != 0


def test_test_first_push_refuses_a_hook_disabling_environment(pushable, monkeypatch, capsys):
    r, remote = pushable
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/tmp/elsewhere")
    assert TF.push(r, ["origin", "HEAD:refs/heads/main"]) == 2
    assert "GIT_CONFIG_KEY_0=core.hooksPath" in capsys.readouterr().err
    assert subprocess.run(["git", "rev-parse", "--verify", "-q", "main"], cwd=remote).returncode != 0


def test_test_first_push_checks_holds_before_running_tests(pushable, capsys):
    r, remote = pushable
    head = g(r, "rev-parse", "HEAD")
    assert HC.main(["--repo", r, "add", head, "--reason", "not ready for the remote yet"]) == 0
    capsys.readouterr()
    assert TF.push(r, ["origin", "HEAD:refs/heads/main"]) == 1
    err = capsys.readouterr().err
    assert "no tests were run" in err and "running the full suite" not in err
    assert not os.path.exists(os.path.join(r, ".git", "harness-receipts.jsonl"))


@pytest.mark.parametrize("args,forced", [
    (["origin", "main"], False), (["-f", "origin", "main"], True), (["-fu", "origin", "main"], True),
    (["--force-with-lease=main", "origin", "main"], True), (["origin", "+HEAD:main"], True),
    (["--follow-tags", "origin", "main"], False),
])
def test_is_forced(args, forced):
    assert F.is_forced(args) is forced


def test_push_help_never_pushes(capsys):
    assert TF.main(["origin", "--help"]) == 0
    assert "usage: python -m harness push" in capsys.readouterr().out
