"""agent-dev-harness: deterministic plumbing around autonomous AI coding agents.

The guiding rule of the whole package: **anything that can be decided by code is decided by code**.
LLM agents produce artifacts (designs, patches, review replies); every *decision about flow* — which
ticket runs next, whether a PR is clean, whether a push may proceed, whether a pod is free — lives in
small pure functions that are unit-tested without any network, git or model access.
"""

__version__ = "0.1.0"
