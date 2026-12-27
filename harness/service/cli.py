"""Command line of the service.

    python -m harness service doctor              would it work here? (read-only)
    python -m harness service setup               create the ticket labels on GitHub
    python -m harness service run                 the loop
    python -m harness service once                one tick, then exit (cron, trying it out)
    python -m harness service status [--json]     what it knows about each ticket
    python -m harness service unit systemd|launchd    print a service file for this checkout

    python -m harness ticket add TITLE [--body T | --body-file F] [--bug] [--ready]
    python -m harness ticket list | show N | ready N | comment N TEXT

    python -m harness pr list | comment N TEXT | merged N | closed N     (the `local` code host only)
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import signal
import sys
import threading
from typing import Dict, List, Optional

from ..core import config as C
from ..core import plugins, statestore
from . import doctor, units
from .engine import Service

RC_ALREADY_RUNNING = 3


def status_text(tickets: Dict[str, dict]) -> str:
    if not tickets:
        return "no tickets yet"
    return "\n".join("%-6s %-12s %-18s %-40s %s" % (n, r["phase"], r.get("job", ""), r.get("title", "")[:40], r.get("pr", ""))
                     for n, r in tickets.items())


def status_json(tickets: Dict[str, dict]) -> str:
    """For scripts: every field is always there, as a string; the title is not shortened."""
    return json.dumps([{"number": n, "phase": r["phase"], "title": r.get("title", ""), "job": r.get("job", ""),
                        "pr": r.get("pr", "")} for n, r in tickets.items()], indent=2)


def _run(cfg: C.Config, once: bool) -> int:
    svc = Service(cfg)
    lock = svc.lock()
    if lock is None:
        sys.stderr.write("another service already uses %s\n" % svc.dir)
        return RC_ALREADY_RUNNING
    with lock:
        if once:
            svc.tick()
            return 1 if svc.loop_errors else 0
        stop = threading.Event()
        for s in (signal.SIGTERM, signal.SIGINT):
            signal.signal(s, lambda *_: stop.set())           # finish the tick; agents keep running
        svc.log("service for %s: %d slot(s), state in %s" % (svc.repo, svc.slots, svc.dir))
        while not stop.is_set():
            svc.tick()
            stop.wait(cfg.float("HARNESS_SERVICE_POLL_S"))
        svc.log("service stopped")
    return 0


def service(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="harness service")
    sub = ap.add_subparsers(dest="op", required=True)
    for name in ("doctor", "setup", "run", "once"):
        sub.add_parser(name)
    sub.add_parser("status").add_argument("--json", action="store_true", help="a JSON array, for scripts")
    sub.add_parser("unit").add_argument("kind", choices=("systemd", "launchd"))
    a = ap.parse_args(argv)
    cfg = C.load()
    try:
        if a.op == "doctor":
            found = doctor.checks(cfg)
            print(doctor.render(found))
            return 1 if any(c.level == doctor.FAIL for c in found) else 0
        if a.op == "setup":
            tracker = plugins.make_tracker(cfg)
            made = tracker.create_labels() if hasattr(tracker, "create_labels") else []
            print("created: %s" % ", ".join(made) if made else "nothing to do")
            return 0
        if a.op == "status":
            state = statestore.load_lenient(os.path.join(cfg.path("HARNESS_SERVICE_DIR"), "tickets.json"))
            tickets = state.get("tickets") or {}
            print(status_json(tickets) if a.json else status_text(tickets))
            return 0
        if a.op == "unit":
            path = C.load_path()
            if a.kind == "systemd":
                sys.stdout.write(units.systemd(python=sys.executable, root=C.CHECKOUT_ROOT, path=path))
            else:
                sys.stdout.write(units.launchd(python=sys.executable, root=C.CHECKOUT_ROOT, path=path,
                                               log=os.path.join(cfg.path("HARNESS_SERVICE_DIR"), "service.log")))
            return 0
        return _run(cfg, a.op == "once")
    except (LookupError, ValueError, OSError, RuntimeError) as e:
        sys.stderr.write("service: %s\n" % e)
        return 2


def ticket(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="harness ticket")
    sub = ap.add_subparsers(dest="op", required=True)
    add = sub.add_parser("add")
    add.add_argument("title")
    g = add.add_mutually_exclusive_group()
    g.add_argument("--body", default="")
    g.add_argument("--body-file")
    add.add_argument("--bug", action="store_true")
    add.add_argument("--ready", action="store_true")
    sub.add_parser("list")
    for name in ("show", "ready", "comment"):
        x = sub.add_parser(name)
        x.add_argument("number")
        if name == "comment":
            x.add_argument("text")
    a = ap.parse_args(argv)
    try:
        t = plugins.make_tracker(C.load())
        if a.op == "add":
            body = a.body
            if a.body_file:
                with open(a.body_file, encoding="utf-8") as f:
                    body = f.read()
            i = t.create(a.title, body, "bug" if a.bug else "feature")
            if a.ready:
                t.set_status(i.number, "ready")
            print(i.number)
            return 0
        if a.op == "list":
            for i in t.list():
                print("%-6s %-12s %s" % (i.number, i.status, i.title))
            return 0
        i = t.get(a.number)
        if i is None:
            sys.stderr.write("no ticket %s\n" % a.number)
            return 1
        if a.op == "ready":
            t.set_status(a.number, "ready")
        elif a.op == "comment":
            t.comment(a.number, a.text)
        else:
            print("%s  [%s]  %s\n\n%s" % (i.number, i.status, i.title, "\n\n---\n".join([i.body, *i.comments])))
        return 0
    except (LookupError, ValueError, OSError, RuntimeError) as e:
        sys.stderr.write("ticket: %s\n" % e)
        return 2


def pr(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="harness pr")
    sub = ap.add_subparsers(dest="op", required=True)
    sub.add_parser("list")
    for name in ("comment", "merged", "closed"):
        x = sub.add_parser(name)
        x.add_argument("number")
        if name == "comment":
            x.add_argument("text")
    a = ap.parse_args(argv)
    try:
        host = plugins.make_codehost(C.load())
        if not hasattr(host, "set_state"):
            sys.stderr.write("pr: only for HARNESS_CODEHOST=local; use your code host's own tools\n")
            return 2
        if a.op == "list":
            for r in host.all().values():
                print("%-4s %-7s %-28s %s" % (r["number"], r["state"], r["branch"], r["title"]))
        elif a.op == "comment":
            host.comment("", a.number, a.text, author=getpass.getuser())
        else:
            host.set_state(a.number, a.op.upper())
        return 0
    except (LookupError, ValueError, OSError, RuntimeError) as e:
        sys.stderr.write("pr: %s\n" % e)
        return 2
