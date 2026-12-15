"""Dispatching work to agents.

* :mod:`.agents` — the ``AgentRunner`` seam and the headless Claude Code runner;
* :mod:`.feature` — the design -> plan -> implement -> review pipeline on one rolling PR.

Planned here (later migration steps): the unattended dispatcher with its watchdog,
rate-limit resume and account switching.
"""
