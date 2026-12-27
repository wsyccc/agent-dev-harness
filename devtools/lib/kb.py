"""kb - this repo's knowledge base (``docs/``): areas, path routing, and what the read gate requires.

Everything here is data plus pure functions (and a read-only walk for the lint):

1. **Areas** (:data:`AREAS`): knowledge is split by "which code you are changing". Each area has
   one design doc under ``docs/design/`` (the read gate requires it before code in that area is
   written) and an optional pitfall directory ``docs/pitfalls/<area>/``.
2. **Routes** (:data:`ROUTES`): path glob -> area(s); the **first** matching rule wins. Every code
   file must be routed (``unrouted``), every rule must match a file (``dead-route``).
3. **Required reading** (:func:`required_docs`): writing any file needs ``AGENTS.md``; writing code
   also needs ``REVIEW_GUIDE.md``, the index ``docs/README.md`` and the design doc of every area the
   path routes to.
4. **Lint** (:func:`scan`, run by ``tests/test_kb.py`` and ``devtools/kb check``): the structure
   above holds, every design doc belongs to an area or to :data:`REFERENCE_DOCS`, the index links
   every design doc, every pitfall card sits in a known area directory and is linked from its
   area's design doc (so reading the design doc surfaces it), and every required doc is small
   enough to be read in one go (:data:`MAX_DOC_BYTES`).
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.realpath(__file__))))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from harness.core import pathglob  # noqa: E402

AGENTS, GUIDE, KB_INDEX = "AGENTS.md", "REVIEW_GUIDE.md", "docs/README.md"
PITFALL_ROOT = "docs/pitfalls"
#: A required document must fit in one Read call; bigger ones get split.
MAX_DOC_BYTES = 40_000
CODE_PREFIXES = ("harness/", "devtools/", "tests/", "githooks/", "examples/", ".claude/", ".github/", ".harness/")
CODE_ROOT_FILES = ("pyproject.toml", "pytest.ini", "requirements-dev.txt", ".env.example", ".gitignore")
SKIP_DIRS = frozenset({".git", ".venv", "venv", "__pycache__", ".pytest_cache", "build", "dist", "node_modules"})
#: Design docs that are not an area's doc but are deliberately part of the knowledge base.
REFERENCE_DOCS: Tuple[str, ...] = ()


@dataclass(frozen=True)
class Area:
    name: str
    title: str
    doc: str


AREAS: Tuple[Area, ...] = (
    Area("core", "package layout, configuration, plugins, state files, card ids, CLI", "docs/design/core.md"),
    Area("pipeline", "pods + scheduler, agent dispatch, feature pipeline, review loop, model-call chain",
         "docs/design/pipeline.md"),
    Area("service", "the loop from ticket to pull request, its setup check and service files", "docs/design/service.md"),
    Area("gates", "command gates and Claude Code hooks (hook bypass, swallowed exit codes, read gate)",
         "docs/design/gates.md"),
    Area("push-gates", "leak gate, pre-push test scope and receipts, release tags, CI", "docs/design/push-gates.md"),
    Area("devtools", "this repo's own dev contract: setup-dev, repo hooks, knowledge-base lint",
         "docs/design/dev-gates.md"),
)
_AREA_NAMES = tuple(a.name for a in AREAS)

ROUTES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("harness/__init__.py", ("core",)),
    ("harness/__main__.py", ("core",)),
    ("harness/core/**", ("core",)),
    ("harness/plugins/**", ("core",)),
    ("harness/knowledge/**", ("core",)),
    ("harness/board/**", ("core",)),
    ("examples/**", ("core",)),
    ("pyproject.toml", ("core",)),
    (".env.example", ("core",)),
    ("harness/dispatch/**", ("pipeline",)),
    ("harness/review/**", ("pipeline",)),
    ("harness/models/**", ("pipeline",)),
    ("harness/pods/**", ("pipeline",)),
    ("harness/service/**", ("service",)),
    ("harness/gates/**", ("gates",)),
    ("harness/hooks/**", ("gates",)),
    ("harness/prepush/**", ("push-gates",)),
    ("harness/leakguard/**", ("push-gates",)),
    ("githooks/**", ("push-gates",)),
    (".github/**", ("push-gates",)),
    (".harness/**", ("push-gates",)),
    ("devtools/**", ("devtools",)),
    (".claude/**", ("devtools",)),
    ("pytest.ini", ("devtools",)),
    ("requirements-dev.txt", ("devtools",)),
    (".gitignore", ("devtools",)),
    ("tests/conftest.py", ("devtools",)),
    ("tests/test_kb.py", ("devtools",)),
    ("tests/test_devtools.py", ("devtools",)),
    ("tests/test_cardid.py", ("core",)),
    ("tests/test_infra.py", ("core",)),
    ("tests/test_config_plugins.py", ("core",)),
    ("tests/test_dedup.py", ("core",)),
    ("tests/test_feature.py", ("pipeline",)),
    ("tests/test_pods.py", ("pipeline",)),
    ("tests/test_proctree.py", ("pipeline",)),
    ("tests/test_dispatch_watchdog.py", ("pipeline",)),
    ("tests/test_orphans.py", ("pipeline",)),
    ("tests/test_structured.py", ("pipeline",)),
    ("tests/test_service.py", ("service", "core")),
    ("tests/test_receipt_runner.py", ("pipeline", "push-gates")),
    ("tests/test_gates.py", ("gates",)),
    ("tests/test_readgate.py", ("gates",)),
    ("tests/test_sharedtree_stopgate.py", ("gates",)),
    ("tests/test_hooks_and_prepush.py", ("gates", "push-gates")),
    ("tests/test_leakguard.py", ("push-gates",)),
    ("tests/test_release.py", ("push-gates",)),
    ("tests/test_pushgates.py", ("push-gates",)),
    ("tests/test_landed.py", ("push-gates",)),
)


def is_code(rel: str) -> bool:
    if rel.endswith(".md"):
        return False
    return rel.startswith(CODE_PREFIXES) or rel in CODE_ROOT_FILES


def route(rel: str) -> Optional[Tuple[str, ...]]:
    for glob, areas in ROUTES:
        if pathglob.match(rel, glob):
            return areas
    return None


def area(name: str) -> Area:
    return next(a for a in AREAS if a.name == name)


def required_docs(rel: str) -> List[str]:
    out = [AGENTS]
    if is_code(rel):
        out += [GUIDE, KB_INDEX]
        for name in route(rel) or ():
            if name in _AREA_NAMES and area(name).doc not in out:
                out.append(area(name).doc)
    return out


def walk(repo: str) -> List[str]:
    out = []
    for d, dirs, files in os.walk(repo):
        dirs[:] = sorted(x for x in dirs if x not in SKIP_DIRS and not os.path.exists(os.path.join(d, x, ".git")))
        for f in files:
            if f.endswith(".pyc") or f == ".DS_Store":
                continue
            out.append(os.path.relpath(os.path.join(d, f), repo).replace(os.sep, "/"))
    return sorted(out)


def _read(repo: str, rel: str) -> Optional[str]:
    try:
        with open(os.path.join(repo, rel), encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def scan(repo: str, files: Optional[Sequence[str]] = None) -> List[str]:
    files = list(files if files is not None else walk(repo))
    out: List[str] = []
    used = set()
    for rel in files:
        if not is_code(rel):
            continue
        for i, (glob, _) in enumerate(ROUTES):
            if pathglob.match(rel, glob):
                used.add(i)
                break
        else:
            out.append("unrouted: %s (add a rule to devtools/lib/kb.py ROUTES)" % rel)
    out += ["dead-route: %s matches no file" % ROUTES[i][0] for i in range(len(ROUTES)) if i not in used]
    for glob, areas in ROUTES:
        out += ["unknown-route-area: %s -> %s" % (glob, a) for a in areas if a not in _AREA_NAMES]
    index = _read(repo, KB_INDEX) or ""
    if not index:
        out.append("missing-doc: %s" % KB_INDEX)
    for a in AREAS:
        text = _read(repo, a.doc)
        if text is None:
            out.append("missing-doc: %s (area %s)" % (a.doc, a.name))
            continue
        if a.doc.split("/", 1)[1] not in index and a.doc not in index:
            out.append("index-missing: %s does not link %s" % (KB_INDEX, a.doc))
        cards = sorted(f for f in files if f.startswith("%s/%s/" % (PITFALL_ROOT, a.name)) and f.endswith(".md"))
        for c in cards:
            if c.count("/") != 3:
                out.append("too-deep: %s" % c)
            elif os.path.basename(c) not in text:
                out.append("unlinked-pitfall: %s is not linked from %s" % (c, a.doc))
    docs = {a.doc for a in AREAS} | set(REFERENCE_DOCS)
    for f in files:
        if f.startswith("docs/design/") and f.endswith(".md") and f not in docs:
            out.append("orphan-doc: %s belongs to no area (AREAS) and is not in REFERENCE_DOCS" % f)
        if f.startswith(PITFALL_ROOT + "/") and f.endswith(".md") and f.count("/") >= 3:
            if f.split("/")[2] not in _AREA_NAMES:
                out.append("unknown-area-dir: %s" % f)
    for rel in [AGENTS, GUIDE, KB_INDEX] + sorted(docs):
        p = os.path.join(repo, rel)
        if os.path.isfile(p) and os.path.getsize(p) > MAX_DOC_BYTES:
            out.append("doc-too-big: %s is %d bytes (> %d): split it" % (rel, os.path.getsize(p), MAX_DOC_BYTES))
    return out
