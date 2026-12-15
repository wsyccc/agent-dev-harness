"""Leak guard: keep private content out of a public repository.

A public repo cannot un-publish: once a commit is pushed, forks and caches keep it. So the check
runs *before* content leaves the machine — on every commit (staged lines, message) and on every
push (each new commit's message and added lines, file names, tag names, and the full tree of the
pushed commit) — and blocks on any finding. There is no skip switch.

Two kinds of rules:

* **built-in shapes** (:mod:`.rules`, public): secrets (key blocks, cloud / VCS / model-vendor
  tokens, credential assignments), private network addresses, personal email addresses,
  home-directory paths. Shapes, never real values;
* **a private denylist** (:mod:`.denylist`): company, product, repo, people and machine names, and
  the id / domain shapes of the vendor tools a deployment uses (``re:`` entries). The
  real list lives *outside* the public repo (``HARNESS_LEAK_DENYLIST``); the repo only ships the
  scanner and an empty template. A configured-but-missing denylist blocks: "cannot judge" is not
  "clean".

The in-repo allowlist (``.harness/leakscan.json``) can exempt *built-in shape* matches only (e.g. a
documented public address). It can never exempt a denylist term — and since the allowlist file is
itself scanned, writing a private term into it is a finding too.

:mod:`.classify` is the companion tool for splitting a private monorepo: it assigns every tracked
file to one category by first-match glob rules and counts leak hits per file, so the split plan is
machine-checkable. Its rules and output stay on the private side.
"""
