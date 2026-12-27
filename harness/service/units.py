"""Service files for systemd and launchd, filled in for this checkout (pure).

Both must leave the agents' own processes alone when the service restarts (``KillMode=process``,
``AbandonProcessGroup``): the default would kill every running job at each update.
"""
from __future__ import annotations

from xml.sax.saxutils import escape

LABEL = "agent-dev-harness"


def _q(s: str) -> str:
    """A systemd value: ``%`` starts a specifier, ``"`` and ``\\`` end or escape the quoting."""
    return '"%s"' % s.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")


def systemd(*, python: str, root: str, path: str) -> str:
    return """[Unit]
Description=agent-dev-harness: works on tickets with coding agents
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=%s
Environment=%s
ExecStart=%s -m harness service run
Restart=always
RestartSec=30
KillMode=process

[Install]
WantedBy=default.target
""" % (root.replace("%", "%%"), _q("PATH=" + path), _q(python).replace("$", "$$"))


def launchd(*, python: str, root: str, path: str, log: str) -> str:
    args = "".join("\n    <string>%s</string>" % escape(a) for a in (python, "-m", "harness", "service", "run"))
    return """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>%s</string>
  <key>ProgramArguments</key>
  <array>%s
  </array>
  <key>WorkingDirectory</key><string>%s</string>
  <key>EnvironmentVariables</key>
  <dict><key>PATH</key><string>%s</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>AbandonProcessGroup</key><true/>
  <key>StandardOutPath</key><string>%s</string>
  <key>StandardErrorPath</key><string>%s</string>
</dict>
</plist>
""" % (LABEL, args, escape(root), escape(path), escape(log), escape(log))
