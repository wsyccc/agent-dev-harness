"""Small CLI over the pure parts: ``python -m harness <command> …``.

    card <id>                         parse a card id / task branch
    plan <queue.json> [--idle N]      what the scheduler would dispatch this tick (no side effects)
    check-cmd <shell command>         run the command gates an agent's Bash call would hit
    explain-failure <log file>        resource-starvation diagnosis of a failed test log
"""
from __future__ import annotations

import argparse
import json
import sys

from . import cardid, starvation
from .gates import gatebypass, pipeverdict, shellsplit
from .pods import scheduler


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="harness")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("card")
    c.add_argument("value")
    p = sub.add_parser("plan")
    p.add_argument("queue")
    p.add_argument("--idle", type=int, default=1)
    k = sub.add_parser("check-cmd")
    k.add_argument("command")
    e = sub.add_parser("explain-failure")
    e.add_argument("log")
    a = ap.parse_args(argv)

    if a.cmd == "card":
        br = cardid.parse_task_branch(a.value)
        card = br.card if br else cardid.parse(a.value)
        if card is None:
            print("not a card id or task branch: %r" % a.value, file=sys.stderr)
            return 1
        print(json.dumps({"card_id": card.card_id, "root": card.root, "sub": card.sub,
                          "branch_kind": br.kind if br else None,
                          "status_target": cardid.tracker_status_target(card.card_id)}))
        return 0
    if a.cmd == "plan":
        with open(a.queue, encoding="utf-8") as f:
            q = json.load(f)
        print(json.dumps(scheduler.plan(q["queue"], a.idle), indent=2))
        return 0
    if a.cmd == "check-cmd":
        rc = 0
        try:
            found = gatebypass.hits(a.command)
        except shellsplit.LexError as ex:
            print("cannot lex (%s): gates would allow" % ex)
            return 0
        if found:
            print(gatebypass.describe(found))
            rc = 2
        swallowed = pipeverdict.swallowed_rc(a.command)
        if swallowed:
            print(pipeverdict.describe(swallowed))
            rc = 2
        if rc == 0:
            print("allowed")
        return rc
    if a.cmd == "explain-failure":
        with open(a.log, encoding="utf-8", errors="replace") as f:
            d = starvation.diagnose(f.read())
        print(starvation.render(d) or "no resource-starvation fingerprint found")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
