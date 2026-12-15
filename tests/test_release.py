import os
import subprocess

from harness.prepush import release as RE

CFG = dict(RE.DEFAULTS)
INIT = '__version__ = "1.2.3"\n'
LOG = "# Changelog\n\n## 1.2.3\n\n- x\n"


def test_release_problems_pure():
    ok = dict(version_source=INIT, changelog=LOG, on_release_branch=True, cfg=CFG)
    assert RE.problems("v1.2.3", **ok) == []
    assert "not a release tag" in RE.problems("nightly", **ok)[0]
    assert "tag says 1.2.4" in RE.problems("v1.2.4", **dict(ok, changelog="## 1.2.4\n"))[0]
    assert any("no '## 1.2.3'" in p for p in RE.problems("v1.2.3", **dict(ok, changelog="## 1.2.30\n")))
    assert any("push the branch first" in p for p in RE.problems("v1.2.3", **dict(ok, on_release_branch=False)))
    unread = RE.problems("v1.2.3", version_source=None, changelog=None, on_release_branch=None, cfg=CFG)
    assert len(unread) == 3 and all("cannot" in p for p in unread)
    assert RE.has_heading("## v1.2.3 - date\n", "1.2.3") and not RE.has_heading("### 1.2.3\n", "1.2.3")


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def test_check_tag_against_a_real_remote(tmp_path):
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    r = tmp_path / "r"
    git(tmp_path, "init", "-q", "-b", "main", str(r))
    for k, v in (("user.email", "dev@example.com"), ("user.name", "Dev"), ("commit.gpgsign", "false")):
        git(r, "config", k, v)
    os.makedirs(r / "harness")
    (r / "harness" / "__init__.py").write_text(INIT)
    (r / "CHANGELOG.md").write_text(LOG)
    git(r, "add", ".")
    git(r, "commit", "-qm", "release")
    sha = git(r, "rev-parse", "HEAD")
    git(r, "remote", "add", "origin", str(remote))
    assert any("not on the remote main" in p or "cannot tell" in p
               for p in RE.check_tag(str(r), "refs/tags/v1.2.3", sha, remote="origin", cfg={}))
    git(r, "push", "-q", "origin", "HEAD:main")   # this throwaway repo has no hooks configured
    assert RE.check_tag(str(r), "refs/tags/v1.2.3", sha, remote="origin", cfg={}) == []
    git(r, "tag", "-a", "v1.2.3", "-m", "annotated")
    tag_obj = git(r, "rev-parse", "v1.2.3")
    assert RE.check_tag(str(r), "refs/tags/v1.2.3", tag_obj, remote="origin", cfg={}) == []
    assert RE.check_tag(str(r), "refs/tags/v9.9.9", sha, remote="origin", cfg={})


def test_version_must_be_one_plain_assignment():
    assert RE.version_of('__version__ = "0.2.0"\n') == "0.2.0"
    assert RE.version_of("__version__ = '0.2.0'  # released\n") == "0.2.0"
    assert RE.version_of('__version__ = "0.2.0" + "-dev"\n') is None          # a prefix is not the value
    assert RE.version_of('__version__ = "0.2.0"\n__version__ = "0.3.0"\n') is None
    assert RE.problems("v0.2.0\n", version_source='__version__ = "0.2.0"\n', changelog="## 0.2.0\n",
                       on_release_branch=True, cfg=dict(RE.DEFAULTS))


def test_version_is_not_taken_when_a_later_statement_changes_it():
    assert RE.version_of('__version__ = "0.2.0"\n__version__ += "-dev"\n') is None
    assert RE.version_of('__version__ = "0.2.0"\n__version__: str\n') is None
