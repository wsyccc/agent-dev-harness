"""Values of ``feature_state.json`` — one place for every status string and loop bound.

Tests deliberately assert *literal* strings, not these constants: if someone edits a constant by
mistake the tests must go red, not follow along.
"""
from __future__ import annotations

FS_DISCUSSING = "discussing"        # human + agent agree requirements (the only manual step)
FS_DESIGN_REVIEW = "design_review"  # design.md is on the feature PR; review it to clean
FS_TASK_IMPL = "task_impl"          # per task: A plans -> B implements -> review to clean
FS_FEATURE_DONE = "feature_done"    # all tasks clean; the PR waits for a human to merge
FS_NEEDS_HUMAN = "needs_human"
FEATURE_STATUS = frozenset({FS_DISCUSSING, FS_DESIGN_REVIEW, FS_TASK_IMPL, FS_FEATURE_DONE, FS_NEEDS_HUMAN})

TS_PENDING = "pending"
TS_PLANNING = "planning"
TS_IMPL = "impl"
TS_REVIEW = "review"
TS_CLEAN = "clean"
TASK_STATUS = frozenset({TS_PENDING, TS_PLANNING, TS_IMPL, TS_REVIEW, TS_CLEAN})

APPEND_KEYS = frozenset({"merged"})

# Loop bounds — every loop that waits on an agent or a reviewer has one, and each ends in needs_human.
MAX_REVIEW_ROUNDS = 8          # respond/re-review ping-pong per task
MAX_REVIEW_STALL_TICKS = 8     # reviewer saw the latest push, PR still not clean, nothing actionable
MAX_IMPL_PUSH_ATTEMPTS = 3     # pre-push hook rejected B's push
MAX_SPAWN_FAIL_ATTEMPTS = 3    # non-rate-limit agent failures in a row

#: Hidden marker appended to every automated PR reply, so watchers can tell them apart.
REPLY_MARKER = "<!-- harness:auto -->"
