"""Feature pipeline: design PR -> per-task plan/implement -> review loop on ONE rolling PR.

Roles: **A** designs and plans, **B** implements and answers review, **C** arbitrates disputes.
A human starts it (agreeing the requirements) and merges the PR at the end; nothing in between
needs one unless the loop escalates. It never merges on its own.
"""
