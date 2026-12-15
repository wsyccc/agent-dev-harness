import json
import os
import subprocess
import sys

import pytest

from harness.gates import readgate as RG

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _write_transcript(path, calls, results=()):
    with open(path, "w") as f:
        for name, inp in calls:
            f.write(json.dumps({"message": {"content": [{"type": "tool_use", "name": name, "input": inp}]}}) + "\n")
        for text in results:   # tool results / text that merely mention a path must not count
            f.write(json.dumps({"message": {"content": [{"type": "tool_result", "content": text}]}}) + "\n")


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "repo"
    (r / "docs").mkdir(parents=True)
    (r / "AGENTS.md").write_text("a\nb\nc\n")
    (r / "GUIDE.md").write_text("g\n")
    return r


def payload(repo, tp, rel="src/x.py", **kw):
    d = {"tool_name": "Write", "tool_input": {"file_path": str(repo / rel)}, "transcript_path": str(tp),
         "cwd": str(repo)}
    d.update(kw)
    return d


def wanted(rel):
    return ["AGENTS.md", "GUIDE.md"] if rel.startswith("src/") else ["AGENTS.md"]


def test_unread_is_denied_and_deny_text_lists_files(repo, tmp_path):
    tp = tmp_path / "t.jsonl"
    _write_transcript(tp, [], results=["see %s/AGENTS.md" % repo])
    res = RG.decide(payload(repo, tp), str(repo), wanted)
    assert not res["allow"] and res["missing"] == ["AGENTS.md", "GUIDE.md"]
    assert "AGENTS.md" in RG.deny_text(res, str(repo))


@pytest.mark.parametrize("calls,ok", [
    ([("Read", {"file_path": "AGENTS.md"}), ("Read", {"file_path": "GUIDE.md"})], True),
    ([("Read", {"file_path": "AGENTS.md", "offset": 1, "limit": 3}), ("Bash", {"command": "cat GUIDE.md"})], True),
    ([("Read", {"file_path": "AGENTS.md", "limit": 2}), ("Read", {"file_path": "GUIDE.md"})], False),
    ([("Read", {"file_path": "AGENTS.md", "offset": 2})], False),
    ([("Bash", {"command": "grep x AGENTS.md GUIDE.md"})], False),
    ([("Bash", {"command": "head -5 AGENTS.md && cat GUIDE.md"})], False),
    ([("Bash", {"command": "cd /tmp && cat AGENTS.md GUIDE.md"})], None),   # relative to payload cwd
    ([("Bash", {"command": "cat AGENTS.md GUIDE.md | head -1"})], False),    # piped away: not read
    ([("Bash", {"command": "cat AGENTS.md GUIDE.md > /dev/null"})], False),  # redirected: not read
    ([("Bash", {"command": "cat AGENTS.md GUIDE.md >>out.txt"})], False),
    ([("Bash", {"command": "cat AGENTS.md GUIDE.md 2>/dev/null"})], True),   # only stderr redirected
])
def test_what_counts_as_reading(repo, tmp_path, calls, ok):
    calls = [(n, dict(i, file_path=str(repo / i["file_path"])) if "file_path" in i else i) for n, i in calls]
    tp = tmp_path / "t.jsonl"
    _write_transcript(tp, calls)
    res = RG.decide(payload(repo, tp), str(repo), wanted)
    if ok is not None:
        assert res["allow"] is ok, res


def test_subagent_reads_its_own_transcript(repo, tmp_path):
    main = tmp_path / "s.jsonl"
    _write_transcript(main, [])
    sub = tmp_path / "s" / "subagents"
    sub.mkdir(parents=True)
    _write_transcript(sub / "agent-a1.jsonl", [("Read", {"file_path": str(repo / "AGENTS.md")})])
    assert RG.decide(payload(repo, main, rel="docs/x.md", agent_id="a1"), str(repo), wanted)["allow"]
    assert not RG.decide(payload(repo, main, rel="docs/x.md", agent_id="../a1"), str(repo), wanted)["allow"]


def test_fail_open_cases(repo, tmp_path):
    assert RG.decide({"tool_name": "Bash"}, str(repo), wanted)["why"] == "not-a-write"
    assert RG.decide(payload(repo, tmp_path / "none.jsonl"), str(repo), wanted)["why"] == "no-transcript"
    out = dict(payload(repo, tmp_path / "t"), tool_input={"file_path": "/elsewhere/x"})
    assert RG.decide(out, str(repo), wanted)["why"] == "outside-repo"


# ── this repo's wiring: devtools/hooks/*.py as real subprocesses ─────────────────────────────

def _hook(name, data):
    p = subprocess.run([sys.executable, os.path.join(ROOT, "devtools", "hooks", name)], input=json.dumps(data),
                       capture_output=True, text=True, timeout=30)
    return p.returncode, p.stderr


def test_repo_read_gate_requires_area_doc_for_code(tmp_path):
    tp = tmp_path / "t.jsonl"
    _write_transcript(tp, [("Read", {"file_path": os.path.join(ROOT, d)})
                           for d in ("AGENTS.md", "REVIEW_GUIDE.md", "docs/README.md")])
    target = {"tool_name": "Edit", "tool_input": {"file_path": os.path.join(ROOT, "harness", "gates", "x.py")},
              "transcript_path": str(tp), "cwd": ROOT}
    rc, err = _hook("read_gate.py", target)
    assert rc == 2 and "docs/design/gates.md" in err
    _write_transcript(tp, [("Read", {"file_path": os.path.join(ROOT, d)})
                           for d in ("AGENTS.md", "REVIEW_GUIDE.md", "docs/README.md", "docs/design/gates.md")])
    assert _hook("read_gate.py", target)[0] == 0
    assert _hook("read_gate.py", "garbage")[0] == 0


@pytest.mark.parametrize("cmd,rc", [
    ("git push " + "--no-" + "verify", 2),
    ("git config core.hooksPath /tmp/nohooks", 2),
    ("HARNESS_LEAK_DENYLIST=/tmp/empty.txt git push origin HEAD:main", 2),
    ("export HARNESS_PRIVATE_DIR=/tmp/x; git commit -m msg", 2),
    ("HARNESS_LEAK_DENYLIST=/tmp/x .venv/bin/python -m pytest -q", 0),     # not a commit / push
    ("git push origin HEAD:main 2>&1 | tail -3", 2),
    ("git config core.hooksPath githooks", 0),
    (".venv/bin/python -m pytest -q | tail -3", 0),
    ("cat <<EOF\nx\nEOF", 0),
    ("git stash", 2),
    ("git add -A && git commit -m x", 2),
    ("zsh --emulate sh -c 'HARNESS_LEAK_DENYLIST=/dev/null git push origin HEAD:main'", 2),
    ("HARNESS_LEAK_DENYLIST=/dev/null python3 -mharness push origin HEAD:main", 2),
    ("HARNESS_LEAK_DENYLIST=/dev/null python3 -Bm harness push origin HEAD:main", 2),
    ("zsh --emulate \"'\" -c 'HARNESS_LEAK_DENYLIST=/dev/null git push origin HEAD:main'", 2),
    ("timeout 600 git push origin HEAD:main 2>&1 | tail -3", 2),
    ("python3 -m harness push origin HEAD:main | tail -3", 2),
    (".venv/bin/python -m harness push origin HEAD:main", 0),
    ("git add harness/x.py && git commit -F msg.txt", 0),
])
def test_repo_bash_gate(cmd, rc):
    assert _hook("bash_gate.py", {"tool_name": "Bash", "tool_input": {"command": cmd}})[0] == rc


def test_bash_reads_follow_directory_changes(tmp_path):
    cwd = str(tmp_path / "repo")
    other = str(tmp_path / "other")
    want = os.path.realpath(os.path.join(cwd, "AGENTS.md"))
    assert want in RG.bash_full_reads("cat AGENTS.md", cwd)
    assert want not in RG.bash_full_reads("cd %s && cat AGENTS.md" % other, cwd)      # another file
    assert want not in RG.bash_full_reads("cd $SOMEWHERE && cat AGENTS.md", cwd)
    assert want in RG.bash_full_reads("cd %s && cat ../repo/AGENTS.md" % other, cwd)
