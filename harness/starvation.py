"""Recognise *resource starvation* so it does not look like "your code is broken".

When several pods share a machine, a full test run can fail like this::

    Test Files  84 failed | 252 passed (336)
         Tests  2738 passed (2738)            <- zero failing test cases
    Error: The service is no longer running   <- esbuild was taken by the OOM killer

An unattended agent reading that tail will start "fixing" code that is fine, and make things worse.

Why the verdict needs a *combination* of signals (do not simplify this away):
"many files failed + zero cases failed" alone is ambiguous — it is also exactly what a broken shared
import / barrel file looks like (every file fails at collection). Telling the agent "just retry" in
that case produces an infinite retry loop. So:

* ``resource-starvation`` (confident): mass file-level failure **and** an infrastructure-death signal;
* ``resource-starvation-suspected``: infra death only — "retry once; if it fails the same way, debug";
* ``mass-collect-failure-ambiguous``: mass failure only — "look at the first failing import";
* nothing matched -> ``None``. Never invent a conclusion.
"""
from __future__ import annotations

import re
from typing import Optional

TAIL_CHARS = 200_000
MASS_FILE_FAILURES = 5

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_TEST_FILES = re.compile(r"^\s*Test Files\s+(?P<body>.+?)\s*$", re.MULTILINE)
_TESTS = re.compile(r"^\s*Tests\s+(?P<body>.+?)\s*$", re.MULTILINE)
_FAILED_N = re.compile(r"(\d+)\s+failed")
_PYTEST_COLLECT = re.compile(r"(\d+)\s+errors?\s+during\s+collection")

_INFRA_DEATH = (
    ("esbuild-service-dead", ("the service is no longer running", "the service was stopped",
                              "service exited with")),
    ("oom", ("javascript heap out of memory", "cannot allocate memory", "out of memory", "enomem",
             "killed process", "signal sigkill", "signal: sigkill")),
    ("worker-died", ("worker exited unexpectedly", "channel closed", "node down: not properly terminated",
                     "crashed while running", "terminating worker thread")),
)


def _last_n_failed(rx, text) -> Optional[int]:
    """Tri-state: the last summary line's ``N failed``; line present without ``failed`` -> 0;
    line absent -> None. "Could not read" must never be conflated with "zero failures"."""
    bodies = rx.findall(text)
    if not bodies:
        return None
    m = _FAILED_N.search(bodies[-1])
    return int(m.group(1)) if m else 0


def signals(text: str) -> dict:
    t = _ANSI.sub("", str(text or ""))[-TAIL_CHARS:]
    low = t.lower()
    infra = [name for name, needles in _INFRA_DEATH if any(n in low for n in needles)]
    files_failed = _last_n_failed(_TEST_FILES, t)
    cases_failed = _last_n_failed(_TESTS, t)
    mass = (files_failed is not None and cases_failed is not None
            and files_failed >= MASS_FILE_FAILURES and cases_failed == 0)
    pyc = _PYTEST_COLLECT.search(t)
    if not mass and pyc and int(pyc.group(1)) >= MASS_FILE_FAILURES:
        mass = not _FAILED_N.search(t)
    return {"mass_collect_failure": bool(mass), "infra": infra,
            "detail": {"test_files_failed": files_failed, "tests_failed": cases_failed,
                       "pytest_collect_errors": int(pyc.group(1)) if pyc else None}}


def diagnose(text: str) -> Optional[dict]:
    s = signals(text)
    mass, infra, d = s["mass_collect_failure"], s["infra"], s["detail"]
    if not mass and not infra:
        return None
    if mass and infra:
        return {"verdict": "resource-starvation", "confident": True,
                "headline": "Machine ran out of resources - retry; this is NOT your code",
                "advice": ("%d test files failed but zero test cases failed, plus infrastructure death "
                           "(%s). Do not edit code based on this output; re-run through the queued "
                           "heavy-job wrapper." % (d["test_files_failed"] or 0, ", ".join(infra)))}
    if infra:
        return {"verdict": "resource-starvation-suspected", "confident": False,
                "headline": "Possibly out of resources - retry once before touching code",
                "advice": ("Infrastructure death signal (%s) without the mass-failure fingerprint. "
                           "Retry once; if it fails the same way, debug it as a code problem."
                           % ", ".join(infra))}
    return {"verdict": "mass-collect-failure-ambiguous", "confident": False,
            "headline": "Many test files failed with zero failing cases - resources or a broken import?",
            "advice": ("No infrastructure death signal. Open the first failing file and check which "
                       "import blew up; a broken shared module produces exactly this shape.")}


def render(d: Optional[dict]) -> str:
    if not isinstance(d, dict):
        return ""
    bar = "-" * 72
    return "\n".join([bar, d["headline"], d["advice"], "(verdict=%s)" % d["verdict"], bar])
