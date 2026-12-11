import json
import os
import subprocess
import sys

import pytest

from harness.prepush import receipt as R
from harness.prepush import run as P

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(ROOT, "harness", "hooks")
NV = "--no-" + "verify"


def run_hook(name, payload):
    p = subprocess.run([sys.executable, os.path.join(HOOKS, name)], input=json.dumps(payload),
                       capture_output=True, text=True, timeout=30)
    return p.returncode, p.stderr


def bash(cmd):
    return {"tool_name": "Bash", "tool_input": {"command": cmd}}


@pytest.mark.parametrize("name,cmd,rc", [
    ("block_gate_bypass.py", "git push " + NV, 2),
    ("block_gate_bypass.py", "git push", 0),
    ("block_gate_bypass.py", "cat <<EOF\nunlexable\nEOF", 0),          # fail open, with trace
    ("require_pipe_verdict.py", "git push 2>&1 | tail -5", 2),
    ("require_pipe_verdict.py", "pytest -q | tail -5", 0),
])
def test_hooks_contract(name, cmd, rc):
    got, err = run_hook(name, bash(cmd))
    assert got == rc, err
    if rc == 2:
        assert "BLOCKED" in err


def test_hooks_ignore_other_tools_and_garbage():
    assert run_hook("block_gate_bypass.py", {"tool_name": "Write", "tool_input": {}})[0] == 0
    p = subprocess.run([sys.executable, os.path.join(HOOKS, "block_gate_bypass.py")], input="not json",
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0


# ── pre-push gate against a real (local, throwaway) git repo ──────────────────────────────────
def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    r = str(tmp_path / "r")
    os.makedirs(os.path.join(r, ".harness"))
    subprocess.run(["git", "init", "-q", r], check=True)
    for k, v in (("user.email", "dev@example.com"), ("user.name", "Dev"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "config", k, v], cwd=r, check=True)
    marker = os.path.join(r, "verdict")
    cfg = {"full": ["{python}", "-c", "import sys; sys.exit(int(open('verdict').read()))"],
           "guard": ["{python}", "-c", "print('guard')"], "cheap_globs": ["docs/*"]}
    with open(os.path.join(r, ".harness", "prepush.json"), "w") as f:
        json.dump(cfg, f)
    with open(marker, "w") as f:
        f.write("0")
    git(r, "add", "-A")
    git(r, "commit", "-qm", "init")
    return r


def head(r):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=r, capture_output=True, text=True).stdout.strip()


def test_prepush_full_then_guard_then_full_on_code(repo):
    ledger = os.path.join(repo, ".git", "harness-receipts.jsonl")
    cfg = P.load_config(repo)
    assert P.test_one(repo, head(repo), cfg, ledger) == 0
    os.makedirs(os.path.join(repo, "docs"))
    open(os.path.join(repo, "docs", "a.md"), "w").write("x")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "docs")
    assert P.test_one(repo, head(repo), cfg, ledger) == 0
    assert [r.scope for r in R.load(ledger)] == [R.FULL, R.GUARD]
    open(os.path.join(repo, "verdict"), "w").write("1")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "break")
    assert P.test_one(repo, head(repo), cfg, ledger) == 1
    assert R.load(ledger)[-1].rc == 1


def test_prepush_tests_the_pushed_commit_not_the_dirty_worktree(repo):
    ledger = os.path.join(repo, ".git", "harness-receipts.jsonl")
    open(os.path.join(repo, "verdict"), "w").write("1")   # uncommitted breakage must not matter
    assert P.test_one(repo, head(repo), P.load_config(repo), ledger) == 0
