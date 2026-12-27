"""Whose words may reach an agent.

A public repository lets anyone comment, and an agent that can run commands treats what it reads as
part of its task. So text from GitHub is passed on only when its author belongs to the project, or is
named by the deployment (``HARNESS_TRUSTED_LOGINS`` — for example a review bot, which GitHub reports as
an outsider). Everybody else's text is dropped, not escaped: there is no safe quoting for a prompt.
"""
from __future__ import annotations

from typing import Iterable, Optional

ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})


def _bare(login: str) -> str:
    login = login.lower()
    return login[:-len("[bot]")] if login.endswith("[bot]") else login      # REST says "x[bot]", GraphQL "x"


def is_trusted(login: Optional[str], association: Optional[str], extra: Iterable[str] = ()) -> bool:
    if str(association or "").upper() in ASSOCIATIONS:
        return True
    return bool(login) and _bare(str(login)) in {_bare(x) for x in extra}
