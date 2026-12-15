"""Model calls: every "ask a model" goes through :func:`chain.run_chain`.

Planned here (later migration steps): model routing and effort tiers on top of an external
account-pool package (third-party, not vendored).
"""
from .chain import CommandEngine, Cooldowns, Outcome, Receipt, run_chain  # noqa: F401
