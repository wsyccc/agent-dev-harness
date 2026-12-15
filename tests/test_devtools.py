import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_setup_dev_check_reports_a_missing_denylist(tmp_path):
    env = dict(os.environ, HARNESS_LEAK_DENYLIST=str(tmp_path / "absent.txt"))
    p = subprocess.run([sys.executable, os.path.join(ROOT, "devtools", "setup-dev"), "--check"],
                       capture_output=True, text=True, env=env, timeout=120)
    assert p.returncode == 1 and "absent.txt does not exist" in p.stdout


def test_hook_scripts_are_executable_in_git():
    out = subprocess.run(["git", "ls-files", "-s", "githooks", "devtools"], cwd=ROOT, capture_output=True,
                         text=True).stdout
    modes = {line.split("\t")[1]: line.split()[0] for line in out.splitlines()}
    for rel in ("githooks/pre-push", "githooks/pre-commit", "githooks/commit-msg", "devtools/setup-dev",
                "devtools/kb", "devtools/hooks/run"):
        if rel in modes:                       # tracked files must carry the executable bit
            assert modes[rel] == "100755", rel
