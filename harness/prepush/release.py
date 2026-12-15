"""Release tags: a pushed ``vX.Y.Z`` must describe a commit that really is release ``X.Y.Z``.

Callers pin this package by tag, so a wrong tag is a broken install for every consumer. On a tag
push the gate checks, at the tagged commit:

1. the tag name is ``vX.Y.Z`` (other tags are refused — this repo publishes release tags only);
2. ``__version__`` in the version file equals ``X.Y.Z``;
3. the changelog has a ``## X.Y.Z`` heading (what changed and what callers must do);
4. the commit is already on the remote's release branch (push the branch first, then the tag) —
   a tag on an unmerged commit pins consumers to code that mainline does not contain. "The remote"
   is the push URL git hands the hook (it can differ from the fetch URL).

Config keys in ``.harness/prepush.json``: ``version_file`` (default ``harness/__init__.py``),
``changelog`` (``CHANGELOG.md``), ``release_branch`` (``main``).
"""
from __future__ import annotations

import re
import subprocess
from typing import Callable, List, Optional

TAG_RE = re.compile(r"^v(\d+\.\d+\.\d+)$")
_VERSION_RE = re.compile(r"^__version__\s*=\s*([\"'])([^\"']+)\1[ \t]*(?:#[^\n]*)?$", re.M)
#: Any statement that starts with ``__version__`` (assignment, annotation, ``+=`` …): there must be
#: exactly one, the plain one, or a later statement could change the value at runtime.
_ANY_VERSION = re.compile(r"^\s*__version__\b", re.M)
DEFAULTS = {"version_file": "harness/__init__.py", "changelog": "CHANGELOG.md", "release_branch": "main"}


def version_of(source: str) -> Optional[str]:
    """The one plain ``__version__ = "X"`` line, or None (none, several, or an expression such as
    ``"1.2.3" + suffix`` — a prefix of the real value must not pass as the version)."""
    src = source or ""
    found = _VERSION_RE.findall(src)
    if len(found) != 1 or len(_ANY_VERSION.findall(src)) != 1:
        return None
    return found[0][1]


def has_heading(changelog: str, version: str) -> bool:
    return bool(re.search(r"^##\s+v?%s(?:\s|$)" % re.escape(version), changelog or "", re.M))


def problems(tag: str, *, version_source: Optional[str], changelog: Optional[str],
             on_release_branch: Optional[bool], cfg: dict) -> List[str]:
    """Pure verdict. ``None`` inputs mean "could not be read" and are problems themselves."""
    m = TAG_RE.fullmatch(tag)
    if not m:
        return ["tag %r is not a release tag vX.Y.Z; only release tags are pushed" % tag]
    want = m.group(1)
    out = []
    got = version_of(version_source) if version_source is not None else None
    if version_source is None:
        out.append("cannot read %s at the tagged commit" % cfg["version_file"])
    elif got != want:
        out.append("%s says __version__ = %r, tag says %s" % (cfg["version_file"], got, want))
    if changelog is None:
        out.append("cannot read %s at the tagged commit" % cfg["changelog"])
    elif not has_heading(changelog, want):
        out.append("%s has no '## %s' section" % (cfg["changelog"], want))
    if on_release_branch is None:
        out.append("cannot tell whether the tagged commit is on the remote %s (fetch, then push again)"
                   % cfg["release_branch"])
    elif not on_release_branch:
        out.append("the tagged commit is not on the remote %s yet: push the branch first, then the tag"
                   % cfg["release_branch"])
    return out


# ── IO ────────────────────────────────────────────────────────────────────────────────────────

def _gitcmd(*args: str) -> List[str]:
    return ["git", "--no-replace-objects", *args]       # judge the objects that are pushed


def _env() -> dict:
    from ..leakguard.gitscan import git_env  # noqa: PLC0415
    return git_env()


def _show(repo: str, sha: str, path: str) -> Optional[str]:
    p = subprocess.run(_gitcmd("cat-file", "blob", "%s:%s" % (sha, path)), cwd=repo, capture_output=True,
                       env=_env())
    return p.stdout.decode("utf-8", "replace") if p.returncode == 0 else None


def _on_remote_branch(repo: str, remote: str, branch: str, sha: str,
                      run: Callable = subprocess.run) -> Optional[bool]:
    p = run(["git", "ls-remote", remote or "origin", "refs/heads/%s" % branch], cwd=repo,
            capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL)
    if p.returncode != 0 or not p.stdout.split():
        return None
    tip = p.stdout.split()[0]
    if run(_gitcmd("cat-file", "-e", tip + "^{commit}"), cwd=repo, capture_output=True, env=_env()).returncode != 0:
        return None
    return run(_gitcmd("merge-base", "--is-ancestor", sha, tip), cwd=repo, capture_output=True,
               env=_env()).returncode == 0


def check_tag(repo: str, tag_ref: str, sha: str, *, remote: str, cfg: dict) -> List[str]:
    c = dict(DEFAULTS)
    c.update({k: cfg[k] for k in DEFAULTS if k in cfg})
    tag = tag_ref[len("refs/tags/"):] if tag_ref.startswith("refs/tags/") else tag_ref
    commit = subprocess.run(_gitcmd("rev-parse", sha + "^{commit}"), cwd=repo, capture_output=True,
                            text=True, errors="replace", env=_env()).stdout.strip()
    if not commit:
        return ["cannot resolve %s to a commit" % tag]
    return problems(tag, version_source=_show(repo, commit, c["version_file"]),
                    changelog=_show(repo, commit, c["changelog"]),
                    on_release_branch=_on_remote_branch(repo, remote, c["release_branch"], commit), cfg=c)
