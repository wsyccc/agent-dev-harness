"""prepush.landed: the verdict, and real repositories with a rebased / reworded / amended commit."""
import os
import subprocess

import pytest

from harness.prepush import landed as L

SHA = "a" * 40


def g(cwd, *args, **env):
    p = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True, env={**os.environ, **env})
    assert p.returncode == 0, p.stderr
    return p.stdout.strip()


def commit(repo, name, text, msg, at="2026-01-01T00:00:00Z"):
    (repo / name).write_text(text)
    g(repo, "add", name)
    g(repo, "commit", "-q", "-m", msg, GIT_AUTHOR_DATE=at)
    return g(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    """(work, other): two clones of one bare remote whose main has one commit."""
    bare, work, other = tmp_path / "r.git", tmp_path / "work", tmp_path / "other"
    g(tmp_path, "init", "-q", "--bare", "-b", "main", str(bare))
    for c in (work, other):
        g(tmp_path, "clone", "-q", str(bare), str(c))
        g(c, "config", "user.name", "dev")
        g(c, "config", "user.email", "dev@example.com")
        g(c, "config", "core.hooksPath", "/dev/null")
        g(c, "checkout", "-q", "-B", "main")
        if c == work:
            commit(work, "base.txt", "1\n2\n3\n", "base")
            g(work, "push", "-q", "origin", "main")
        else:
            g(other, "pull", "-q", "origin", "main")
    return work, other


@pytest.mark.guard
@pytest.mark.parametrize("sha,kw,state", [
    ("", {}, L.UNKNOWN),
    (SHA, {"fetch_error": "no network", "ancestor_rc": 0}, L.UNKNOWN),      # an old local ref proves nothing
    (SHA, {"ancestor_rc": 0}, L.LANDED),
    (SHA, {"ancestor_rc": 128}, L.UNKNOWN),
    (SHA, {"ancestor_rc": 1, "rewritten": "b" * 40}, L.REWRITTEN),
    (SHA, {"ancestor_rc": 1, "rewritten": ""}, L.NOT_LANDED),
    (SHA, {"ancestor_rc": 1, "rewritten": None}, L.UNKNOWN),
])
def test_judge(sha, kw, state):
    args = dict({"fetch_error": "", "ancestor_rc": None, "rewritten": None}, **kw)
    assert L.judge("x", sha, want="origin/main", **args).state == state


@pytest.mark.guard
def test_the_worst_answer_wins():
    def r(state):
        return L.Landing("x", SHA, state, "")
    assert L.overall([r(L.LANDED), r(L.REWRITTEN)]) == 0
    assert L.overall([r(L.LANDED), r(L.NOT_LANDED)]) == 1
    assert L.overall([r(L.NOT_LANDED), r(L.UNKNOWN), r(L.LANDED)]) == 2
    assert L.overall([]) == 2


def test_unpushed_then_pushed(repos):
    work, _ = repos
    sha = commit(work, "a.txt", "a\n", "add a")
    assert L.check(str(work), ["HEAD"])[0].state == L.NOT_LANDED
    g(work, "push", "-q", "origin", "main")
    assert L.check(str(work), [sha, "nope", "--all"])[0].state == L.LANDED
    assert [r.state for r in L.check(str(work), ["nope", "--all"])] == [L.UNKNOWN, L.UNKNOWN]


def test_what_others_pushed_is_fetched_first(repos):
    work, other = repos
    sha = commit(other, "o.txt", "o\n", "other")
    g(other, "push", "-q", "origin", "main")
    g(work, "fetch", "-q", str(other), "main")                  # the object is here, origin/main is old
    assert L.check(str(work), [sha])[0].state == L.LANDED


def _rebase_and_push(work, other, *edit):
    commit(other, "o.txt", "o\n", "other work")
    g(other, "push", "-q", "origin", "main")
    old = g(work, "rev-parse", "HEAD")
    g(work, "pull", "-q", "--rebase", "origin", "main")
    if edit:
        g(work, *edit)
    g(work, "push", "-q", "origin", "main")
    new = g(work, "rev-parse", "HEAD")
    assert new != old
    return old, new


def test_a_rebased_commit_is_found_under_its_new_id(repos):
    work, other = repos
    commit(work, "a.txt", "a\n", "add a")
    old, new = _rebase_and_push(work, other)
    r = L.check(str(work), [old])[0]
    assert (r.state, r.landed_as) == (L.REWRITTEN, new)


def test_a_reworded_commit_is_found_by_its_patch(repos):
    work, other = repos
    commit(work, "a.txt", "a\n", "add a")
    old, new = _rebase_and_push(work, other, "commit", "-q", "--amend", "-m", "better words")
    r = L.check(str(work), [old])[0]
    assert (r.state, r.landed_as) == (L.REWRITTEN, new)


@pytest.mark.parametrize("fixed", ["a\nmore\n", "b\n"])          # another size; the same number of lines
def test_an_amended_change_is_not_the_same_change(repos, fixed):
    """Same subject, author and author time - but what landed has other content."""
    work, _ = repos
    old = commit(work, "a.txt", "a\n", "add a")
    (work / "a.txt").write_text(fixed)
    g(work, "add", "a.txt")
    g(work, "commit", "-q", "--amend", "--no-edit")
    g(work, "push", "-q", "origin", "main")
    assert L.check(str(work), [old])[0].state == L.NOT_LANDED


def test_empty_commits_are_not_matched_by_their_words(repos):
    work, other = repos
    g(work, "commit", "-q", "--allow-empty", "-m", "marker", GIT_AUTHOR_DATE="2026-01-01T00:00:00Z")
    old = g(work, "rev-parse", "HEAD")
    commit(other, "o.txt", "o\n", "x")
    g(other, "commit", "-q", "--allow-empty", "-m", "marker", GIT_AUTHOR_DATE="2026-01-01T00:00:00Z")
    g(other, "push", "-q", "origin", "main")
    assert L.check(str(work), [old])[0].state == L.NOT_LANDED


def test_no_remote_is_unknown_and_the_cli_says_so(repos, capsys):
    work, _ = repos
    assert L.main(["--repo", str(work)]) == 0
    assert "HEAD: landed" in capsys.readouterr().out
    g(work, "remote", "set-url", "origin", str(work.parent / "gone.git"))
    assert L.main(["--repo", str(work), "HEAD"]) == 2
    assert "cannot fetch" in capsys.readouterr().err


def test_too_many_commits_to_search_is_unknown(repos, monkeypatch):
    work, other = repos
    commit(work, "a.txt", "a\n", "add a")
    old, _ = _rebase_and_push(work, other)
    monkeypatch.setattr(L, "MAX_SCAN", 0)
    assert L.check(str(work), [old])[0].state == L.UNKNOWN
