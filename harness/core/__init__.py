"""Core infrastructure every other package builds on (standard library only).

* :mod:`.atomicio` / :mod:`.flockwait` / :mod:`.statestore` — the one way to publish and
  read-merge-write JSON state files;
* :mod:`.ratelimit` — the shared verdict for "is this pod rate-limited";
* :mod:`.cardid` — the single parser for card ids and task branches;
* :mod:`.tracker` — the ``IssueTracker`` seam (implementations live in :mod:`harness.plugins`);
* :mod:`.config` — every configurable value, loaded from the environment / a ``.env`` file;
* :mod:`.plugins` — resolves a plugin name (or ``module:attr`` spec) to its implementation.
"""
