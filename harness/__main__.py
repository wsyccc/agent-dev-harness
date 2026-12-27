"""Small CLI over the pure parts: ``python -m harness <command> …``.

    card <id>                         parse a card id / task branch
    plan <queue.json> [--idle N]      what the scheduler would dispatch this tick (no side effects)
    check-cmd <shell command>         run the command gates an agent's Bash call would hit
    explain-failure <log file>        resource-starvation diagnosis of a failed test log
    leak-scan [--tree REV] [--commits REV…] [--file F…] [--builtin-only]
                                      run the leak gate's scanner (exit 1 = findings, 2 = cannot judge)
    split-classify --repo DIR --rules F [--rev REV] [--out F | --check F]
                                      assign every tracked file of DIR to a category (see leakguard.classify)
    config [--example | --show]       the configuration registry (render .env.example / resolved values)
    push [git push args]              run the full suite before git connects, then push (prepush/testfirst)
    hold add|release|list|log …       push holds: "do not push this commit yet" (prepush/holds)
    branch-check <repo> <branch>      may an automated push of <branch> run from this work tree?
    landed [<rev>…]                   is this work on the remote branch, also after a rebase? (prepush/landed)
    killtree [--dry-run] <pid>…       stop process trees and the process groups they lead (pods/proctree)
    orphans [--stop]                  leftovers of dead test runs, orphaned agent sessions (pods/orphans)
    dispatch start|done|block|status|stop|resume|run …
                                      unattended task in its own worktree, kept going by a watchdog
    service doctor|setup|run|once|status|unit …
                                      the loop: tickets -> agents -> pull requests -> review (service/)
    ticket add|list|show|ready|comment …
                                      tickets of the configured tracker, from the shell
    pr list|comment|merged|closed …   pull requests of the `local` code host
"""
from __future__ import annotations

import argparse
import json
import os
import sys

from .core import cardid
from .core import config as C
from .prepush import starvation
from .gates import gatebypass, pipeverdict, shellsplit
from .pods import scheduler


#: Commands with their own argument parsing (``push`` passes everything through to ``git push``).
DELEGATED = {
    "push": "harness.prepush.testfirst",
    "hold": "harness.prepush.holdcli",
    "branch-check": "harness.prepush.branchcheck",
    "landed": "harness.prepush.landed",
    "killtree": "harness.pods.proctree",
    "orphans": "harness.pods.orphans",
    "dispatch": "harness.dispatch.jobs",
    "service": "harness.service.cli:service",
    "ticket": "harness.service.cli:ticket",
    "pr": "harness.service.cli:pr",
}


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in DELEGATED:
        import importlib  # noqa: PLC0415
        mod, _, fn = DELEGATED[args[0]].partition(":")
        return int(getattr(importlib.import_module(mod), fn or "main")(args[1:]) or 0)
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
    ls = sub.add_parser("leak-scan")
    ls.add_argument("--repo", default=".")
    ls.add_argument("--tree", action="append", default=[], help="scan every file of this revision")
    ls.add_argument("--commits", nargs="+", default=[],
                    help="rev-list arguments; scan message, names and added lines of each commit")
    ls.add_argument("--file", nargs="+", default=[], help="scan these files as plain text")
    ls.add_argument("--builtin-only", action="store_true",
                    help="built-in shapes only, no private denylist (for CI, which never has it)")
    sc = sub.add_parser("split-classify")
    sc.add_argument("--repo", required=True)
    sc.add_argument("--rules", required=True)
    sc.add_argument("--rev", default="HEAD")
    sc.add_argument("--out")
    sc.add_argument("--check", metavar="TABLE")
    sc.add_argument("--no-scan", action="store_true", help="skip the leak-hit columns (faster)")
    cf = sub.add_parser("config")
    cf.add_argument("--example", action="store_true", help="print the generated .env.example")
    cf.add_argument("--show", action="store_true", help="print resolved values and their source")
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
    if a.cmd == "leak-scan":
        return _leak_scan(a)
    if a.cmd == "split-classify":
        return _split_classify(a)
    if a.cmd == "config":
        if a.example:
            sys.stdout.write(C.render_env_example())
            return 0
        cfg = C.load()
        for k in C.KEYS:
            print("%-32s %-40s [%s]" % (k.name, cfg.raw(k.name) or "''", cfg.source.get(k.name)))
        for n in cfg.unknown:
            print("unknown key in env file (ignored): %s" % n)
        return 0
    return 2


def _leak_scan(a) -> int:
    from .leakguard import denylist as D
    from .leakguard import gitscan as G
    from .leakguard.hook import make_scanner
    from .leakguard.scan import dedupe, load_allow_file, render
    try:
        scanner = make_scanner(a.repo, builtin_only=a.builtin_only)
        found = []
        for rev in a.tree:
            found += G.scan_tree(a.repo, rev, scanner.with_allow(G.allow_at(a.repo, rev)))
        if a.commits:
            G.check_history_view(a.repo)
            s = scanner.with_allow(G.allow_at(a.repo, "HEAD"))
            ident = G.own_identity(a.repo)
            for sha in G._text(G._git(a.repo, "rev-list", "--reverse", *a.commits)).split():
                found += G.scan_commit(a.repo, sha, s, exempt_identity=ident)
        if a.file:
            s = scanner.with_allow(load_allow_file(a.repo))
            for path in a.file:
                with open(path, encoding="utf-8", errors="replace") as f:
                    found += s.scan_text(f.read(), path)
    except (D.DenylistError, ValueError, OSError, G.GitError) as e:
        print("leak-scan: cannot judge: %s" % e, file=sys.stderr)
        return 2
    found = dedupe(found)
    if found:
        print(render(found))
        return 1
    print("leak-scan: clean (%s)" % ("built-in rules only" if a.builtin_only
                                     else "%d private term(s) + built-in rules" % len(scanner.terms)))
    return 0


def _split_classify(a) -> int:
    from .leakguard import classify as K
    from .leakguard import denylist as D
    from .leakguard import gitscan as G
    from .leakguard.hook import make_scanner
    try:
        with open(a.rules, encoding="utf-8") as f:
            rules_text = f.read()
        scanner = None if a.no_scan else make_scanner(a.repo)
        rev = a.rev
        old = None
        if a.check:
            with open(a.check, encoding="utf-8") as f:
                old = f.read()
            rev = K.table_rev(old) or rev
        table, rows, bad, cats = K.run(a.repo, rules_text, rev=rev, scanner=scanner,
                                       rules_name=os.path.basename(a.rules))
    except (D.DenylistError, ValueError, OSError, G.GitError) as e:
        print("split-classify: cannot judge: %s" % e, file=sys.stderr)
        return 2
    print(K.summary(rows, cats))
    if old is not None and old != table:
        bad.append("stale-table: %s differs from a fresh run at %s (regenerate with --out)" % (a.check, rev[:12]))
    if a.out:
        from .core import atomicio
        atomicio.write_text_atomic(a.out, table)
        print("wrote %s" % a.out)
    for b in bad[:50]:
        print("  ! %s" % b)
    if len(bad) > 50:
        print("  ! … and %d more" % (len(bad) - 50))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
