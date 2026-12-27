"""Built-in notifiers: ``log`` (standard output), ``command`` and ``webhook``.

``command`` runs ``HARNESS_NOTIFY_CMD`` with the title as last argument and the text on standard input.
``webhook`` posts ``{"<HARNESS_NOTIFY_WEBHOOK_FIELD>": "<title>\\n<text>"}`` to
``HARNESS_NOTIFY_WEBHOOK_URL`` — the shape most chat tools accept for incoming webhooks. The URL is a
secret (whoever has it can post): it is never logged or put into an error message.

They raise when a message could not be delivered; the service logs that and carries on.
"""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
import urllib.error
import urllib.request

from ...core import config as C

TIMEOUT_S = 30


class LogNotifier:
    def send(self, title: str, text: str) -> None:
        sys.stdout.write("[notify] %s\n%s\n" % (title, "\n".join("    " + x for x in text.split("\n"))))
        sys.stdout.flush()


class CommandNotifier:
    def __init__(self, cfg: C.Config):
        self.argv = shlex.split(cfg.str("HARNESS_NOTIFY_CMD"))
        if not self.argv:
            raise ValueError("the command notifier needs HARNESS_NOTIFY_CMD")

    def send(self, title: str, text: str) -> None:
        try:
            p = subprocess.run([*self.argv, title], input=text, capture_output=True, text=True, timeout=TIMEOUT_S)
        except (OSError, subprocess.SubprocessError) as e:
            raise RuntimeError("notify command: %s" % type(e).__name__) from None
        if p.returncode != 0:
            raise RuntimeError("notify command exited %d: %s" % (p.returncode, p.stderr.strip()[-200:]))


class WebhookNotifier:
    def __init__(self, cfg: C.Config):
        self.url, self.field = cfg.str("HARNESS_NOTIFY_WEBHOOK_URL"), cfg.str("HARNESS_NOTIFY_WEBHOOK_FIELD")
        if not self.url.startswith(("https://", "http://")):
            raise ValueError("the webhook notifier needs an http(s) HARNESS_NOTIFY_WEBHOOK_URL")

    def send(self, title: str, text: str) -> None:
        body = json.dumps({self.field: "%s\n%s" % (title, text)}).encode("utf-8")
        req = urllib.request.Request(self.url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT_S):
                pass
        except urllib.error.HTTPError as e:
            raise RuntimeError("webhook answered %d" % e.code) from None
        except (OSError, ValueError) as e:
            raise RuntimeError("webhook: %s" % type(e).__name__) from None
