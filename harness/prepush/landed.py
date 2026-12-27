"""Has this work landed? — answered from the remote, also after a rebase (pure verdict + thin IO).

"Done" is claimed too early in two ways: the push was rejected and nobody noticed, or the commit id
quoted as evidence is the one from before a rebase and exists on no remote branch. Whatever depends
on the task then starts from a base that does not contain it.

Rule: a commit counts as landed only when the freshly fetched remote branch contains it, or contains
the same change under another id:

=========== ================================================================== =====
state        when                                                               exit
=========== ================================================================== =====
landed       the remote branch contains the commit                              0
rewritten    it contains the same change under another id (``landed_as``)       0
not-landed   it contains neither                                                1
unknown      the revision is not a commit here, the fetch failed, or git        2
             could not answer
=========== ================================================================== =====

"Cannot tell" is never "landed": the local ``origin/main`` may be hours old, so without a successful
fetch there is no verdict. Several revisions together are as good as the worst one.

A rewritten commit is recognised by its patch id alone, which survives a rebase and a reworded message.
Subject, author and author time are deliberately not evidence: an amend keeps all three, so the version
*before* the last correction would count as landed. The price is a few honest "not-landed" answers for
work that is there: a rebase that had to resolve a conflict, or a squash with other commits. Merges and
empty commits have no patch and are only ever matched by id. (Patch ids ignore whitespace.)

Landed means "in the branch's history": a later revert does not change the answer.
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from typing import Callable, Iterable, List, NamedTuple, Optional, Tuple

from ..core import config as C
from . import holdcli

LANDED, REWRITTEN, NOT_LANDED, UNKNOWN = "landed", "rewritten", "not-landed", "unknown"
RC = {LANDED: 0, REWRITTEN: 0, NOT_LANDED: 1, UNKNOWN: 2}
FETCH_TIMEOUT_S = 90
GIT_TIMEOUT_S = 60
MAX_SCAN = 2000                 # commits of the remote branch searched for a rewritten one
GitFn = Callable[..., Tuple[int, str]]


class Landing(NamedTuple):
    rev: str
    sha: str
    state: str
    why: str
    landed_as: str = ""


def judge(rev: str, sha: str, *, fetch_error: str, ancestor_rc: Optional[int], rewritten: Optional[str],
          want: str) -> Landing:
    """Pure. ``ancestor_rc``: exit code of ``merge-base --is-ancestor``; ``rewritten``: the id the change
    has on ``want``, ``""`` = searched and not found, None = the search could not be done."""
    if not sha:
        return Landing(rev, "", UNKNOWN, "not a commit in this repository")
    if fetch_error:
        return Landing(rev, sha, UNKNOWN, "cannot fetch, so the local %s may be old: %s" % (want, fetch_error[:200]))
    if ancestor_rc == 0:
        return Landing(rev, sha, LANDED, "%s contains it" % want, sha)
    if ancestor_rc != 1:
        return Landing(rev, sha, UNKNOWN, "git could not compare it with %s" % want)
    if rewritten:
        return Landing(rev, sha, REWRITTEN, "%s contains the same change as %s" % (want, rewritten[:12]), rewritten)
    if rewritten is None:
        return Landing(rev, sha, UNKNOWN, "%s does not contain this id, and git could not search it for the "
                                          "same change" % want)
    return Landing(rev, sha, NOT_LANDED, "%s does not contain it" % want)


def overall(results: Iterable[Landing]) -> int:
    """Exit code for all: unknown over not-landed over landed; nothing checked = unknown."""
    return max((RC[r.state] for r in results), default=RC[UNKNOWN])


def git_in(repo: str) -> GitFn:
    env = C.child_env(set_={"GIT_TERMINAL_PROMPT": "0"})

    def run(*args: str, timeout: float = GIT_TIMEOUT_S) -> Tuple[int, str]:
        try:
            p = subprocess.run(["git", "--no-replace-objects", *args], cwd=repo, capture_output=True, text=True,
                               errors="replace", stdin=subprocess.DEVNULL, env=env, timeout=timeout)
        except subprocess.TimeoutExpired:
            return 124, "git %s: no answer within %ds" % (args[0], timeout)
        except OSError as e:
            return 127, str(e)
        return p.returncode, (p.stdout if p.returncode == 0 else p.stdout + p.stderr).strip()
    return run


def find_rewritten(repo: str, sha: str, want: str, git: GitFn) -> Optional[str]:
    """The id under which ``want`` carries the change of ``sha``; ``""`` = it does not; None = cannot tell."""
    rc, base = git("merge-base", sha, want)
    if rc != 0:
        return "" if rc == 1 else None                  # 1 = no common history
    rng = "%s..%s" % (base, want)
    rc, n = git("rev-list", "--count", "--no-merges", rng)
    if rc != 0 or not n.isdigit() or int(n) > MAX_SCAN:
        return None
    pid = holdcli.commit_patch_id(repo, sha)
    if not pid:
        return ""
    ids = holdcli._patch_id_lines(repo, [rng])
    return None if ids is None else ids.get(pid, "")


def check(repo: str, revs: Iterable[str], *, remote: str = "origin", branch: str = "main",
          git: Optional[GitFn] = None) -> List[Landing]:
    """Fetch ``remote``'s ``branch`` once, then judge every revision."""
    git = git or git_in(repo)
    want, ref = "%s/%s" % (remote, branch), "refs/remotes/%s/%s" % (remote, branch)
    shas = []
    for rev in revs:
        rc, out = git("rev-parse", "--verify", "-q", rev + "^{commit}") if rev and not rev.startswith("-") else (1, "")
        shas.append((rev, out if rc == 0 else ""))
    err = ""
    if any(s for _, s in shas):
        rc, out = git("fetch", "-q", remote, "+refs/heads/%s:%s" % (branch, ref), timeout=FETCH_TIMEOUT_S)
        err = "" if rc == 0 else out or "git fetch exited %d" % rc
    results = []
    for rev, sha in shas:
        anc, rewritten = None, None
        if sha and not err:
            anc = git("merge-base", "--is-ancestor", sha, ref)[0]
            if anc == 1:
                rewritten = find_rewritten(repo, sha, ref, git)
        results.append(judge(rev, sha, fetch_error=err, ancestor_rc=anc, rewritten=rewritten, want=want))
    return results


def main(argv=None) -> int:
    """``python -m harness landed [--repo R] [--remote origin] [--branch main] <rev>…``"""
    ap = argparse.ArgumentParser(prog="harness landed", description="is this work on the remote branch? "
                                 "(exit 0 = yes, 1 = no, 2 = cannot tell)")
    ap.add_argument("revs", nargs="*", default=["HEAD"], metavar="rev")
    ap.add_argument("--repo", default=".")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--branch", default="main")
    a = ap.parse_args(argv)
    results = check(a.repo, a.revs or ["HEAD"], remote=a.remote, branch=a.branch)
    for r in results:
        (sys.stdout if RC[r.state] == 0 else sys.stderr).write("%s: %s: %s\n" % (r.rev, r.state, r.why))
    return overall(results)
