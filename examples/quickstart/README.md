# Quickstart (no credentials needed)

```bash
devtools/setup-dev                                            # .venv, hooks, self-check
.venv/bin/python -m harness plan examples/quickstart/queue.json --idle 2
.venv/bin/python -m harness card bug/1234-2
.venv/bin/python -m harness check-cmd "git push 2>&1 | tail -5"   # blocked (exit 2), with the reason
.venv/bin/python -m harness leak-scan --builtin-only --tree HEAD  # what CI runs on this repo
.venv/bin/python -m harness config                              # every configuration key and its source
```

`queue.json` has five tickets: two independent ones, one that waits for a prerequisite, one with
two prerequisites, and one with a dangling prerequisite (reported as blocked).

## The whole way, on a toy repository

Needs `claude` (logged in); no GitHub. Tickets and pull requests are JSON files, the remote is a bare
repository. It uses a little of your Claude usage.

```bash
export DEMO=$(mktemp -d) H="$PWD/.venv/bin/python -m harness"      # in the harness checkout, bash
git init -q --bare -b main $DEMO/origin.git && git clone -q $DEMO/origin.git $DEMO/app
git -C $DEMO/app config user.name Demo && git -C $DEMO/app config user.email demo@example.com
git -C $DEMO/app checkout -q -B main
echo 'def add(a, b): return a + b' > $DEMO/app/calc.py
git -C $DEMO/app add calc.py && git -C $DEMO/app commit -qm init && git -C $DEMO/app push -q origin main

export HARNESS_SERVICE_REPO=demo/calc HARNESS_SERVICE_CHECKOUT=$DEMO/app HARNESS_CODEHOST=local
export HARNESS_TRACKER_FILE=$DEMO/tickets.json HARNESS_CODEHOST_FILE=$DEMO/prs.json
export HARNESS_SERVICE_DIR=$DEMO/service HARNESS_DISPATCH_DIR=$DEMO/jobs HARNESS_DISPATCH_WORKTREE_ROOT=$DEMO/trees
export HARNESS_SERVICE_POLL_S=5 HARNESS_WATCH_POLL_S=5 HARNESS_DISPATCH_CLAUDE_ARGS="--permission-mode auto"

$H service doctor
$H ticket add "Add a subtract function" --body "calc.py needs subtract(a, b), with a unittest." --ready
$H ticket add "Add a multiply function" --body "Depends on: #1" --ready
$H service run                         # leave it running; Ctrl-C stops it, agents carry on
```

In a second shell (same exports): `$H service status`, `$H pr list`, and be the reviewer:

```bash
$H pr comment 1 "Please test negative numbers too."
git -C $DEMO/app merge origin/<branch from pr list> && git -C $DEMO/app push origin main
```

The merge finishes ticket 1 and starts ticket 2. What the permission mode means, and how to run it on
GitHub: [docs/deploy.md](../../docs/deploy.md).
