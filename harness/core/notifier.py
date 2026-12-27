"""The notifier seam: how the service reaches a person.

Only two kinds of message leave: something needs a decision (a pull request to review, a ticket the
agent cannot finish) or the service itself is failing. Progress goes to the log and to ``status``; a
channel that also reports progress is muted within a week, and then the important message is missed.
"""
from __future__ import annotations

from typing import Protocol


class Notifier(Protocol):
    def send(self, title: str, text: str) -> None: ...
