# Knowledge base — index

Read this before changing code (the read gate checks). Then read the design doc of the area you
are changing; `devtools/kb which <path>` names it.

| Area | Design doc | Covers |
| --- | --- | --- |
| core | [design/core.md](design/core.md) | package layout and roadmap packages, configuration registry and `.env.example`, plugin seams, state files, card ids, duplicate check for issues, CLI, examples |
| pipeline | [design/pipeline.md](design/pipeline.md) | pod scheduler, occupancy, process trees and leftovers, agent seam, feature pipeline, unattended dispatch and watchdog, review loop and arbiter, model-call chain, checked JSON answers |
| service | [design/service.md](design/service.md) | the loop from ticket to merged pull request, setup check, service files (how to run it: [deploy.md](deploy.md)) |
| gates | [design/gates.md](design/gates.md) | command gates (hook bypass, swallowed exit codes, shared work tree), Stop-time foreground-wait gate, shell lexer, read gate, Claude Code hook wrappers |
| push-gates | [design/push-gates.md](design/push-gates.md) | leak gate (built-in shapes, private denylist, allowlist, CI), split classifier, pre-push order, receipt-scoped tests, release tags, push holds, test-first push, branch check, test-worktree reaper, landed check |
| devtools | [design/dev-gates.md](design/dev-gates.md) | this repo's dev contract: `devtools/setup-dev`, repo hooks in `.claude/settings.json`, knowledge-base routing and lint |

Pitfalls: `docs/pitfalls/<area>/<topic>.md`, each linked from its area's design doc. How to write
one: [pitfalls/README.md](pitfalls/README.md).

Structure rules (lint: `devtools/kb check`, `tests/test_kb.py`): every code file routes to an area
(`devtools/lib/kb.py` `ROUTES`); every design doc belongs to an area; every pitfall card is linked
from its area doc; every document the read gate requires fits in one read.
