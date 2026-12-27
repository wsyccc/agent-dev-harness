"""Ask a model for data, get checked data or a clear failure — never half an answer.

    res = ask_structured(prompt, engines, {"title": str, "severity": ("low", "high"), "tags?": [str]},
                         purpose="triage")
    if res.ok: use(res.value)
    else:      fall_back(res.kind, res.errors)

A model that was asked for JSON sometimes answers in prose, forgets a key or invents a value. Every
call site used to repair that in its own way; the dangerous way is a default value that looks like an
answer. Here the reasons go back to the model **once** (``retries``), and if the answer is still wrong
the result is a failure without a value.

* An answer without a JSON object that has the required keys fails that engine, and the chain moves on
  (:func:`~harness.models.chain.run_chain`). A wrong type or value is re-asked with the reasons, through
  the whole chain again.
* No answer at all (every engine cooling, timed out, broken) is an infrastructure failure: asking again
  changes nothing, so it is not re-asked (``kind="unavailable"``). An interrupted call stays stopped.
* ``budget_s`` covers all rounds together.

**Use it with read-only engines only.** A wrong answer means the prompt runs again; if the first run
already changed something, the second changes it twice.

Shapes are plain Python (no schema library): a type (``str``, ``int``, ``float``, ``bool``, ``dict``,
``list``, ``object`` = anything), ``[shape]`` = list of it, a tuple = one of these literals, a dict = an
object with these keys, where ``"key?"`` may be missing or null. Unknown keys are allowed.
"""
from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from typing import Any, Callable, List, Optional, Sequence

from . import chain as M

UNAVAILABLE, INVALID, STOPPED = "unavailable", "invalid", "stopped"
MAX_REASONS = 8                 # more would drown the point
ECHO_CHARS = 40                 # how much of a wrong value is quoted back
_NAMES = {str: "a string", int: "an integer", float: "a number", bool: "true or false", dict: "an object",
          list: "a list"}


@dataclass
class Structured:
    ok: bool = False
    value: Any = None           # only when ok
    kind: str = ""              # "" | unavailable | invalid | stopped
    errors: List[str] = field(default_factory=list)     # reasons of the last rejected answer
    engine: str = ""
    receipts: List[M.Receipt] = field(default_factory=list)     # one per round


def _echo(v: Any) -> str:
    s = json.dumps(v, ensure_ascii=False, default=str)
    return s[:ECHO_CHARS] + ("…" if len(s) > ECHO_CHARS else "")


def problems(value: Any, shape: Any, at: str = "") -> List[str]:
    """Why ``value`` does not have ``shape`` (empty = it does), one line per place."""
    where = at or "the answer"
    if shape is object:
        return []
    if isinstance(shape, dict):
        if not isinstance(value, dict):
            return ["%s: must be an object (got %s)" % (where, _echo(value))]
        out = []
        for key, sub in shape.items():
            name, optional = (key[:-1], True) if key.endswith("?") else (key, False)
            path = "%s.%s" % (at, name) if at else name
            if name not in value:
                out += [] if optional else ["%s: missing" % path]
            elif not (optional and value[name] is None):
                out += problems(value[name], sub, path)
        return out
    if isinstance(shape, list):
        if len(shape) != 1:
            raise ValueError("a list shape has exactly one item shape: %r" % (shape,))
        if not isinstance(value, list):
            return ["%s: must be a list (got %s)" % (where, _echo(value))]
        return [p for i, v in enumerate(value) for p in problems(v, shape[0], "%s[%d]" % (where, i))]
    if isinstance(shape, tuple):
        ok = any(type(value) is type(x) and value == x for x in shape)
        return [] if ok else ["%s: must be one of %s (got %s)" % (where, ", ".join(_echo(x) for x in shape), _echo(value))]
    if shape not in _NAMES:
        raise ValueError("not a shape: %r" % (shape,))
    if shape is float:          # JSON has one number type; json.loads also accepts NaN and Infinity
        good = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    else:
        good = isinstance(value, shape) and not (shape is int and isinstance(value, bool))
    return [] if good else ["%s: must be %s (got %s)" % (where, _NAMES[shape], _echo(value))]


def required(shape: dict) -> List[str]:
    return [k for k in shape if not k.endswith("?")]


def find_object(text: str, keys: Sequence[str]) -> Optional[dict]:
    """The last outermost JSON object in ``text`` that has all ``keys`` (models explain first and answer
    last, with or without a code fence)."""
    dec, found, i, text = json.JSONDecoder(), None, 0, text or ""
    while True:
        i = text.find("{", i)
        if i < 0:
            return found
        try:
            obj, i = dec.raw_decode(text, i)
        except (ValueError, RecursionError):
            i += 1
            continue
        if isinstance(obj, dict) and all(k in obj for k in keys):
            found = obj


def describe(shape: Any) -> Any:
    """The shape as JSON-able text for the prompt."""
    if isinstance(shape, dict):
        return {k[:-1] + " (optional)" if k.endswith("?") else k: describe(v) for k, v in shape.items()}
    if isinstance(shape, list):
        return [describe(shape[0])]
    if isinstance(shape, tuple):
        return "one of " + ", ".join(json.dumps(x, ensure_ascii=False) for x in shape)
    return "anything" if shape is object else _NAMES[shape]


def first_prompt(prompt: str, shape: dict) -> str:
    return "%s\n\nAnswer with one JSON object of this form:\n%s" % (
        prompt, json.dumps(describe(shape), ensure_ascii=False, indent=2))


def reask_prompt(asked: str, errors: Sequence[str]) -> str:
    return "%s\n\nYour previous answer was rejected:\n%s\nCorrect this and answer with the JSON object only." % (
        asked, "\n".join("- " + e for e in errors[:MAX_REASONS]))


def ask_structured(prompt: str, engines: Sequence[M.Engine], shape: dict, *, purpose: str, retries: int = 1,
                   check: Optional[Callable[[dict], Optional[str]]] = None, budget_s: float = 600,
                   clock: Callable[[], float] = time.monotonic, **chain_args: Any) -> Structured:
    """``check(value)`` returns a reason to reject an answer of the right shape (empty / None = fine).
    ``chain_args`` go to ``run_chain`` (``cwd``, ``cooldowns``, ``ledger_path``)."""
    keys = required(shape)
    if not keys:                # any object, even an example quoted in the prose, would be "the answer"
        raise ValueError("the shape needs at least one required key")
    if retries < 0:
        raise ValueError("retries must not be negative")
    asked, out, deadline = first_prompt(prompt, shape), Structured(), clock() + budget_s
    for n in range(retries + 1):
        left = deadline - clock()
        if n and left < M.MIN_LEG_S:
            break               # out.kind / out.errors of the last round stand
        r = M.run_chain(reask_prompt(asked, out.errors) if n else asked, engines, purpose=purpose, budget_s=left,
                        validate=lambda t: find_object(t, keys) is not None, clock=clock, **chain_args)
        out.receipts.append(r)
        if r.ok:
            value = find_object(r.text, keys)
            errors = problems(value, shape)
            if not errors and check:
                why = check(value)
                errors = [str(why)] if why else []
            if not errors:
                return Structured(True, value, "", [], r.engine, out.receipts)
            out.kind, out.errors = INVALID, errors
        elif r.status == "stopped":
            out.kind, out.errors = STOPPED, ["the call was interrupted"]
            break
        elif any(a["kind"] == M.INVALID for a in r.attempts):
            out.kind, out.errors = INVALID, ["no JSON object with the keys: %s" % ", ".join(keys)]
        else:
            out.kind = UNAVAILABLE
            out.errors = ["no engine answered (%s)" % ", ".join("%s: %s" % (a["engine"], a["kind"]) for a in r.attempts)]
            break
    return out
