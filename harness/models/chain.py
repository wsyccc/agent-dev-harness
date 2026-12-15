"""One entry point for "ask a model": an ordered fallback chain with budgets, cooldowns and receipts.

Rules this module enforces so individual call sites cannot get them wrong:

* **Order is data, not code.** A chain is a list of engines (e.g. local model -> vendor A -> vendor B);
  callers pass the chain, they do not hard-code a model.
* **Budget reservation.** Each leg's deadline leaves room for the legs after it, so a slow first
  engine cannot eat the whole budget and leave the fallback with no time.
* **Classified failure.** ``rate_limited`` puts that engine in a cooldown (persisted, shared across
  processes) and moves on; ``error`` / ``timeout`` / ``auth`` / invalid output move on;
  ``cancelled`` **stops** the chain — a user's Ctrl-C must not cascade into three more vendors.
* **Honest result.** If nothing succeeded the receipt says ``failed`` with every attempt listed; it
  never silently falls back to some hard-coded default model.
* **One receipt per call** appended to a JSONL ledger (which engine ran, why the others did not,
  how long) — the raw material for tuning the chain order later.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional, Protocol, Sequence

from ..core import atomicio
from ..core import config as C

OK, RATE_LIMITED, AUTH, ERROR, TIMEOUT, CANCELLED, INVALID = (
    "ok", "rate_limited", "auth", "error", "timeout", "cancelled", "invalid_output")
DEFAULT_COOLDOWN_S = 1800  # fallback when the config cannot be read; normally HARNESS_MODEL_COOLDOWN_S
MIN_LEG_S = 30


@dataclass
class Outcome:
    kind: str
    text: str = ""
    retry_after_s: Optional[float] = None
    detail: str = ""


class Engine(Protocol):
    name: str

    def run(self, prompt: str, *, cwd: str, timeout_s: float) -> Outcome: ...


@dataclass
class Receipt:
    purpose: str
    status: str = "failed"           # done | failed | stopped
    engine: str = ""
    text: str = ""
    attempts: List[dict] = field(default_factory=list)
    duration_s: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status == "done"


class Cooldowns:
    """``{engine: until_epoch}`` in a small JSON file, published atomically."""

    def __init__(self, path: Optional[str] = None, *, now: Callable[[], float] = time.time):
        self.path, self.now = path, now
        self._mem: Dict[str, float] = {}

    def _load(self) -> Dict[str, float]:
        if not self.path:
            return dict(self._mem)
        try:
            with open(self.path, encoding="utf-8") as f:
                return {k: float(v) for k, v in json.load(f).items()}
        except (OSError, ValueError):
            return {}

    def until(self, engine: str) -> float:
        return self._load().get(engine, 0.0)

    def cooling(self, engine: str) -> bool:
        return self.until(engine) > self.now()

    def mark(self, engine: str, seconds: float) -> None:
        d = self._load()
        d[engine] = self.now() + max(1.0, seconds)
        if self.path:
            atomicio.write_json_atomic(self.path, d)
        else:
            self._mem = d


def run_chain(prompt: str, engines: Sequence[Engine], *, purpose: str, cwd: str = ".",
              budget_s: float = 600, cooldowns: Optional[Cooldowns] = None,
              validate: Optional[Callable[[str], bool]] = None,
              ledger_path: Optional[str] = None,
              clock: Callable[[], float] = time.monotonic) -> Receipt:
    cd = cooldowns or Cooldowns()
    ok_out = validate or (lambda t: bool((t or "").strip()))
    r = Receipt(purpose=purpose)
    t0 = clock()
    deadline = t0 + budget_s
    live = [e for e in engines if not cd.cooling(e.name)]
    for e in engines:
        if e not in live:
            r.attempts.append({"engine": e.name, "kind": "skipped_cooldown"})
    for i, e in enumerate(live):
        reserve = MIN_LEG_S * (len(live) - i - 1)
        leg_s = deadline - reserve - clock()
        if leg_s < MIN_LEG_S:
            r.attempts.append({"engine": e.name, "kind": "skipped_budget"})
            continue
        started = clock()
        try:
            out = e.run(prompt, cwd=cwd, timeout_s=leg_s)
        except KeyboardInterrupt:
            out = Outcome(CANCELLED, detail="interrupted")
        except Exception as ex:  # noqa: BLE001 - an engine bug is a failed leg, not a crashed chain
            out = Outcome(ERROR, detail="%s: %s" % (type(ex).__name__, ex))
        if out.kind == OK and not ok_out(out.text):
            out = Outcome(INVALID, detail="output failed validation")
        r.attempts.append({"engine": e.name, "kind": out.kind, "detail": out.detail[:300],
                           "seconds": round(clock() - started, 1)})
        if out.kind == OK:
            r.status, r.engine, r.text = "done", e.name, out.text
            break
        if out.kind == CANCELLED:
            r.status = "stopped"
            break
        if out.kind == RATE_LIMITED:
            cd.mark(e.name, out.retry_after_s or _default_cooldown())
    r.duration_s = round(clock() - t0, 1)
    if ledger_path:
        row = asdict(r)
        row.pop("text")
        row["at"] = time.time()
        os.makedirs(os.path.dirname(os.path.abspath(ledger_path)), exist_ok=True)
        with open(ledger_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")
    return r


def _default_cooldown() -> float:
    try:
        return C.load().int("HARNESS_MODEL_COOLDOWN_S")
    except ValueError:
        return DEFAULT_COOLDOWN_S


# ── a generic CLI-backed engine ────────────────────────────────────────────────────────────────

RATE_LIMIT_RE = re.compile(r"rate.?limit|usage limit|too many requests|\b429\b|quota exceeded", re.I)
AUTH_RE = re.compile(r"unauthori[sz]ed|\b401\b|invalid api key|not logged in|authentication", re.I)


def classify_exit(rc: int, stdout: str, stderr: str) -> str:
    """Map a CLI run to an outcome kind. Pure; output text decides only when rc != 0."""
    if rc == 0:
        return OK
    blob = (stderr or "") + "\n" + (stdout or "")[-4000:]
    if rc in (130, -2):
        return CANCELLED
    if RATE_LIMIT_RE.search(blob):
        return RATE_LIMITED
    if AUTH_RE.search(blob):
        return AUTH
    return ERROR


@dataclass
class CommandEngine:
    """Runs ``argv + [prompt]`` (or feeds the prompt on stdin) — wraps any model CLI."""
    name: str
    argv: List[str]
    prompt_on_stdin: bool = False

    def run(self, prompt: str, *, cwd: str, timeout_s: float) -> Outcome:
        args = list(self.argv) if self.prompt_on_stdin else [*self.argv, prompt]
        try:
            p = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout_s,
                               input=prompt if self.prompt_on_stdin else None)
        except subprocess.TimeoutExpired:
            return Outcome(TIMEOUT, detail="no answer within %.0fs" % timeout_s)
        except FileNotFoundError:
            return Outcome(ERROR, detail="%s not installed" % self.argv[0])
        kind = classify_exit(p.returncode, p.stdout, p.stderr)
        return Outcome(kind, text=p.stdout if kind == OK else "", detail=(p.stderr or "")[-300:])
