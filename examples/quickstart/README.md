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

The end-to-end path (local ticket -> pod -> implement -> push gate -> review -> report) arrives
with the dispatcher and the tracker / code-host plugins in later steps.
