# service — from a ticket to a merged pull request

How to run it: [../deploy.md](../deploy.md). This page is for changing it.

## Modules

| Module | What |
| --- | --- |
| `harness/service/flow.py` | every decision, pure: `after_job`, `after_publish`, `push_failure`, `dependencies`, `schedule_view` |
| `harness/service/engine.py` | `Service.tick`: reads, asks `flow`, does it |
| `harness/service/texts.py` | the words sent to agents and people |
| `harness/service/doctor.py` | read-only setup check; every FAIL says what to do |
| `harness/service/units.py` | systemd / launchd files |
| `harness/service/cli.py` | `service`, `ticket`, `pr` commands; `service status --json` is an interface for scripts: keep its fields |

It adds no second scheduler, watchdog or verifier: `pods.scheduler.plan` picks tickets, `dispatch.jobs`
runs and verifies the agent. The feature pipeline (`dispatch/feature/`, a reviewed design and several
tasks on one pull request) is a separate way of working and is not started by the service.

## Rules

1. **State before side effect.** The row is saved, then the thing happens. Every step can be repeated: a
   push of the same commit, `create_pr` (one per branch), a driver for a job that has one.
2. **Messages go through the outbox** (status, comments, notifications). At worst one is sent twice.
3. **"Ready" counts only with an empty outbox.** Before that, the label may be the one we have not
   removed yet, and the service would answer its own question.
4. **A person's text is data with an author.** Only trusted authors reach an agent (`plugins/trust.py`),
   and the ticket is checked for edits after its approval (`changed_after_ready`, optional in a tracker).
5. **An agent never pushes, opens or merges.** It commits; the job driver verifies; the service pushes, with
   the repository's hooks, never forced.
6. **Whose problem is a failed push?** Network and credentials: try again at the next tick, say so after
   five. Hooks and tests: back to the agent, three times, then a person.
7. **Everything ends.** Review rounds, push refusals and driver restarts are bounded and end with a person;
   the bounds are constants in `flow.py`. A person who marks the ticket ready again resets them.
8. **Feedback is remembered by id, not by time.** Clocks differ between machines, and a time watermark
   loses the comment that is written while the others are being read.
9. **The service may die at any time.** Agents run in their own sessions; a driver that is gone is started
   again and picks up from the job directory.

## Seams

`IssueTracker` (`local_json`, `github`), `PullRequests` (`github`, `local`), `Notifier` (`log`, `command`,
`webhook`), or `module:attribute` for your own. A tracker needs the statuses `ready`, `working`, `review`,
`needs_human` and `done`.
