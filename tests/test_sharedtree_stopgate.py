"""Shared-work-tree gate (stash / sweeping staging) and the Stop-time foreground-wait gate."""
import json
import os
import subprocess
import sys

import pytest

from harness.gates import sharedtree as S
from harness.gates import stopgate as G

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOKS = os.path.join(ROOT, "harness", "hooks")


@pytest.mark.guard
@pytest.mark.parametrize("cmd,token", [
    ("git stash", "git stash"),
    ("git stash push -m wip -- lib/x.py", "git stash push"),
    ("git stash save wip", "git stash save"),
    ("git stash -m push", "git stash"),                       # the message is not the action
    ("git -C ../other stash", "git stash"),
    ("cd sub && git stash -u", "git stash"),
    ("if true; then git stash; fi", "git stash"),
    ("bash -lc 'git stash'", "git stash"),
    ("git add -A", "git add -A"),
    ("git add --all docs", "git add --all"),
    ("git add -u", "git add -u"),
    ("git add .", "git add ."),
    ("git add -- :/", "git add :/"),
    ("git commit -a -m x", "git commit -a"),
    ("git commit -am x", "git commit -am"),
    ("git commit --all -F msg", "git commit --all"),
    ("git add --al", "git add --al"),                          # git accepts unique prefixes
    ("git add --upd", "git add --upd"),
    ("git add --renormalize", "git add --renormalize"),        # implies -u
    ("git add --a", "git add --a"),                            # older git: unique prefix of --all
    ("zsh --emulate sh -c 'git stash'", "git stash"),
    ("zsh --emulate \"'\" -c 'git stash'", "git stash"),
    ("timeout 60 git stash", "git stash"),
    ("git commit -m x .", "git commit ."),
    ("git commit -- :/", "git commit :/"),
])
def test_takes_other_agents_work(cmd, token):
    found = S.hits(cmd)
    assert [f["token"] for f in found] == [token]


@pytest.mark.parametrize("cmd", [
    "git stash list", "git stash show -p", "git stash pop", "git stash apply stash@{1}",
    "git stash drop", "git add lib/x.py tests/test_x.py", "git add -p lib/x.py",
    "git commit -m 'add all the things'", "git commit -F msg.txt", "git commit -ma",   # -m takes 'a'
    "git commit --amend --no-edit", "git log --grep stash", "echo git stash", "git add -- -A",
    "git commit -m .", "git commit --message . lib/x.py", "git commit -F . -- lib/x.py",
    "git add --dry-run lib/x.py", "git commit lib/x.py tests/test_x.py", "git commit --mess . lib/x.py",
])
def test_leaves_own_work_alone(cmd):
    assert S.hits(cmd) == []


def test_describe_names_the_token_and_the_way_forward():
    text = S.describe(S.hits("git add -A && git stash"))
    assert "`git add -A`" in text and "`git stash`" in text and "git add <path>" in text


def _task(i, status, **kw):
    return dict({"id": i, "type": "local_bash", "status": status, "description": "full suite"}, **kw)


def test_stop_gate_blocks_headless_with_running_tasks():
    d = G.decide(entrypoint="sdk-cli", payload={"background_tasks": [_task("b1", "running", command="pytest"),
                                                                     _task("b2", "completed")]})
    assert d.action == G.BLOCK and "b1" in d.message and "b2" not in d.message and "`pytest`" in d.message


@pytest.mark.parametrize("entrypoint,payload,why", [
    ("cli", {"background_tasks": [_task("b1", "running")]}, G.WHY_INTERACTIVE),     # a person decides
    ("", {"background_tasks": [_task("b1", "running")]}, G.WHY_INTERACTIVE),
    ("sdk-cli", {"background_tasks": []}, G.WHY_NOTHING_RUNNING),
    ("sdk-cli", {"background_tasks": [_task("b1", "killed")]}, G.WHY_NOTHING_RUNNING),
    ("sdk-cli", {}, G.WHY_UNREPORTED),
    ("sdk-cli", None, G.WHY_UNREPORTED),
])
def test_stop_gate_allows(entrypoint, payload, why):
    d = G.decide(entrypoint=entrypoint, payload=payload)
    assert d.action == G.ALLOW and d.why == why
    assert bool(d.message) == (why == G.WHY_UNREPORTED)          # "cannot tell" is said out loud


def test_stop_gate_counts_malformed_and_statusless_entries_as_running():
    d = G.decide(entrypoint="sdk-cli", payload={"background_tasks": ["junk", {"id": "x"}],
                                                "stop_hook_active": True})
    assert d.action == G.BLOCK and "?" in d.message and "x" in d.message


def _run(name, payload, env_extra=None):
    env = {k: v for k, v in os.environ.items() if k != "CLAUDE_CODE_ENTRYPOINT"}
    env.update(env_extra or {})
    return subprocess.run([sys.executable, os.path.join(HOOKS, name)], input=json.dumps(payload),
                          capture_output=True, text=True, timeout=30, env=env)


def test_shared_tree_hook_contract():
    p = _run("block_shared_tree.py", {"tool_name": "Bash", "tool_input": {"command": "git stash"}})
    assert p.returncode == 2 and "BLOCKED" in p.stderr
    p = _run("block_shared_tree.py", {"tool_name": "Bash", "tool_input": {"command": "git add a.py"}})
    assert p.returncode == 0


def test_foreground_wait_hook_contract():
    payload = {"background_tasks": [_task("b9", "running")]}
    p = _run("require_foreground_wait.py", payload, {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"})
    assert p.returncode == 0 and json.loads(p.stdout)["decision"] == "block" and "b9" in p.stdout
    p = _run("require_foreground_wait.py", payload, {"CLAUDE_CODE_ENTRYPOINT": "cli"})
    assert p.returncode == 0 and p.stdout == ""
    p = subprocess.run([sys.executable, os.path.join(HOOKS, "require_foreground_wait.py")], input="not json",
                       capture_output=True, text=True, timeout=30)
    assert p.returncode == 0 and p.stdout == "" and "allowing" in p.stderr
