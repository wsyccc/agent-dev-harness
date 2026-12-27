"""Configuration: every value a deployment may change, declared once in :data:`KEYS`.

Why a registry instead of ``os.environ.get`` at each call site: a value read in one module and
documented nowhere is a value nobody can find when a deployment misbehaves. So:

* every configurable value is a :class:`Key` here (name, default, what it does, an example);
* ``.env.example`` at the repo root is **generated** from this table (``python -m harness config
  --example``) and a test compares the two, so the documented list is complete by construction;
* another test fails if any module outside this one reads ``os.environ`` directly;
* asking for a name that is not registered raises ``KeyError`` — never a silent default.

Sources, highest priority first:

1. the process environment;
2. an env file: ``HARNESS_ENV_FILE`` if set, else ``.env`` at the checkout root (if it exists).
   Only registered names are taken from it; anything else is reported by :attr:`Config.unknown`;
3. the key's default.

Keys marked ``env_only`` come from the process environment only (they decide where the leak gate
looks for private files, or which env file to read); an env file cannot reach them, and
``.env.example`` lists them commented out.

The env-file parser (:func:`parse_env_file`) is deliberately small: ``KEY=value`` lines, optional
``export`` prefix, ``#`` comments, single or double quotes around the whole value. No variable
interpolation and no multi-line values — a config file that needs a shell to read is not data.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

#: The checkout root (the directory that contains the ``harness`` package).
CHECKOUT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
KINDS = ("str", "int", "float", "path", "paths")


@dataclass(frozen=True)
class Key:
    name: str
    default: str
    help: str
    example: str
    kind: str = "str"        # one of KINDS; "paths" = os.pathsep-separated list
    env_only: bool = False   # taken from the process environment only, never from an env file


KEYS: Tuple[Key, ...] = (
    Key("HARNESS_ENV_FILE", "",
        "Path of the env file to load instead of `.env` at the checkout root. Must be set in the "
        "process environment (an env file cannot point at itself).",
        "/etc/agent-dev-harness/env", kind="path", env_only=True),
    Key("HARNESS_PRIVATE_DIR", "~/.config/agent-dev-harness",
        "Directory for deployment-private files that must never be committed to a public repo "
        "(the leak denylist, file-split rules). Keep it outside every repository. Process "
        "environment only, like the next key: a `.env` inside the checkout must not be able to "
        "redirect the leak gate.",
        "~/.config/agent-dev-harness", kind="path", env_only=True),
    Key("HARNESS_LEAK_DENYLIST", "",
        "Private term list(s) the leak gate blocks on, separated by the OS path separator. Empty = "
        "`$HARNESS_PRIVATE_DIR/leak-denylist.txt`. A missing file blocks commits and pushes; an "
        "empty file means 'nothing private'; a file inside a git work tree is refused. Format: "
        "examples/private/leak-denylist.txt.",
        "~/.config/agent-dev-harness/leak-denylist.txt", kind="paths", env_only=True),
    Key("HARNESS_PREPUSH_LOCK_TIMEOUT_S", "1800",
        "Seconds a push waits for another push's test run on the same machine before giving up.",
        "1800", kind="int"),
    Key("HARNESS_KILL_GRACE_S", "3",
        "Seconds `python -m harness killtree` waits between TERM and KILL.",
        "3", kind="float"),
    Key("HARNESS_PROTECTED_BRANCHES", "main master",
        "Space-separated branch names an automated push must never push from a work tree that is "
        "checked out on them (`python -m harness branch-check`).",
        "main master release"),
    Key("HARNESS_STATE_LOCK_TIMEOUT_S", "60",
        "Seconds a state-file writer waits for the file lock before failing with the holder's pid.",
        "60", kind="float"),
    Key("HARNESS_TRACKER", "local_json",
        "IssueTracker plugin: a built-in name (`local_json`, `github`) or a `module:attribute` spec.",
        "my_pkg.trackers:JiraTracker"),
    Key("HARNESS_TRACKER_FILE", "state/tracker.json",
        "Data file of the `local_json` tracker.",
        "state/tracker.json", kind="path"),
    Key("HARNESS_CODEHOST", "github",
        "CodeHost plugin: a built-in name (`github`, `local`) or a `module:attribute` spec.",
        "github"),
    Key("HARNESS_CODEHOST_LOGIN", "",
        "Account the harness acts as on the code host; its own comments are never treated as "
        "review feedback. Required by the `github` plugin.",
        "my-bot"),
    Key("HARNESS_CODEHOST_SHARED_LOGIN", "0",
        "1 = a person reviews with the same account the harness acts as; then only comments with the "
        "harness's hidden marker count as its own. Better: give the harness its own account.",
        "1", kind="int"),
    Key("HARNESS_CODEHOST_FILE", "state/prs.json",
        "Data file of the `local` code host.",
        "state/prs.json", kind="path"),
    Key("HARNESS_TRUSTED_LOGINS", "",
        "Space-separated accounts outside the project whose comments may reach an agent (e.g. a review "
        "bot). Owners, members and collaborators of the repository always may; nobody else.",
        "my-review-bot"),
    Key("HARNESS_LABEL_PREFIX", "agent:",
        "Prefix of the status labels of the `github` tracker (`agent:ready`, `agent:working`, …).",
        "agent:"),
    Key("HARNESS_NOTIFIER", "log",
        "Notifier plugin for messages that need a person: `log`, `command`, `webhook`, or a "
        "`module:attribute` spec.",
        "webhook"),
    Key("HARNESS_NOTIFY_CMD", "",
        "Command of the `command` notifier: title as last argument, text on standard input.",
        "/usr/local/bin/notify"),
    Key("HARNESS_NOTIFY_WEBHOOK_URL", "",
        "URL of the `webhook` notifier (a secret: whoever has it can post).",
        "https://chat.example.com/hooks/REPLACE_ME"),
    Key("HARNESS_NOTIFY_WEBHOOK_FIELD", "text",
        "JSON field the `webhook` notifier puts the message in.",
        "content"),
    Key("HARNESS_SERVICE_REPO", "",
        "Repository `python -m harness service` works on (`owner/name`). One service per repository.",
        "octo-org/octo-app"),
    Key("HARNESS_SERVICE_CHECKOUT", "",
        "Local clone of that repository (remote `origin`). The service adds work trees to it and never "
        "changes the files checked out in it.",
        "/srv/agents/octo-app", kind="path"),
    Key("HARNESS_SERVICE_BASE", "main",
        "Branch the service starts work from and opens pull requests against.",
        "main"),
    Key("HARNESS_SERVICE_DIR", "~/.cache/agent-dev-harness/service",
        "State directory of the service (queue, lock).",
        "/var/lib/agent-dev-harness/service", kind="path"),
    Key("HARNESS_SERVICE_SLOTS", "1",
        "How many tickets agents work on at the same time.",
        "2", kind="int"),
    Key("HARNESS_SERVICE_POLL_S", "60",
        "Seconds between two service ticks.",
        "60", kind="float"),
    Key("HARNESS_SERVICE_PUSH_TIMEOUT_S", "3600",
        "Longest time a push may take, the repository's own pre-push hook included.",
        "3600", kind="float"),
    Key("HARNESS_GH_BIN", "gh",
        "GitHub CLI executable used by the `github` plugins.",
        "/usr/local/bin/gh"),
    Key("HARNESS_CLAUDE_BIN", "claude",
        "Claude Code CLI executable used to run headless agent turns.",
        "/usr/local/bin/claude"),
    Key("HARNESS_AGENT_TIMEOUT_S", "3600",
        "Wall-clock limit for one headless agent turn.",
        "3600", kind="int"),
    Key("CLAUDE_CODE_ENTRYPOINT", "",
        "Set by Claude Code for the processes it starts (hooks included); `sdk-cli` = a headless "
        "`claude -p` run. Read by the foreground-wait Stop hook to tell headless sessions from "
        "interactive ones. Not something to set by hand.",
        "sdk-cli", env_only=True),
    Key("HARNESS_CLAUDE_CONFIG_DIR", "~/.claude",
        "Claude Code configuration directory the dispatched sessions use; their transcripts are read "
        "from `<dir>/projects/*/<session id>.jsonl`. Must be the directory Claude Code really writes "
        "to (its own CLAUDE_CONFIG_DIR, when set): a wrong one = no transcript = the job ends blocked "
        "after HARNESS_WATCH_NO_TRANSCRIPT_S.",
        "~/.claude", kind="path"),
    Key("HARNESS_DISPATCH_DIR", "~/.cache/agent-dev-harness/dispatch",
        "State directory of `python -m harness dispatch` jobs (task, markers, events, outcome).",
        "~/.cache/agent-dev-harness/dispatch", kind="path"),
    Key("HARNESS_DISPATCH_WORKTREE_ROOT", "",
        "Where dispatch creates its git worktrees (`wt-<job id>`). Empty = next to the repository.",
        "/srv/agent-worktrees", kind="path"),
    Key("HARNESS_DISPATCH_BRANCH_PREFIX", "dispatch",
        "Branch name prefix of dispatch jobs (`<prefix>/<job id>`).",
        "agent"),
    Key("HARNESS_DISPATCH_CLAUDE_ARGS", "",
        "Extra arguments for every dispatched `claude -p` turn (shell-quoted), e.g. a permission mode.",
        "--permission-mode acceptEdits"),
    Key("HARNESS_AGENT_ENV_DROP", "GH_TOKEN GITHUB_TOKEN HARNESS_NOTIFY_WEBHOOK_URL",
        "Space-separated environment variables a dispatched agent does not get. Keeps credentials out "
        "of its environment; it is not a sandbox (an agent runs as the same user as the service).",
        "GH_TOKEN GITHUB_TOKEN MY_SECRET"),
    Key("HARNESS_DISPATCH_NOTIFY_CMD", "",
        "Optional command run when a dispatch job ends, with the path of its `outcome.json` appended "
        "(the seam for chat / mail notifications). Empty = no notification.",
        "/usr/local/bin/notify-outcome"),
    Key("HARNESS_WATCH_POLL_S", "30",
        "Seconds between watchdog ticks of a dispatch job.",
        "30", kind="float"),
    Key("HARNESS_WATCH_NUDGE_IDLE_S", "1200",
        "Seconds a dispatched session may sit idle after a turn that did not run the finish command "
        "before the watchdog nudges it (a silent working session waits 3x as long, at least an hour).",
        "1200", kind="float"),
    Key("HARNESS_WATCH_MAX_ROUNDS", "30",
        "Resume rounds a watchdog may start for one job before it marks the job blocked (resumes "
        "after a usage limit do not count).",
        "30", kind="int"),
    Key("HARNESS_WATCH_NO_TRANSCRIPT_S", "1800",
        "Seconds a dispatch job may have no (or an empty) session transcript before the watchdog marks "
        "it blocked.",
        "1800", kind="float"),
    Key("HARNESS_WATCH_MAX_BUSY_S", "21600",
        "Seconds another process may run a dispatch job's session or work tree, with no finish marker, "
        "before the watchdog stops waiting and marks the job blocked.",
        "21600", kind="float"),
    Key("HARNESS_WATCH_MAX_LIMITED_S", "172800",
        "Total seconds a dispatch job may sleep on usage limits with no real work in between (a resumed "
        "turn of 10 minutes or more, or a resume by hand, resets the count) before the watchdog marks "
        "it blocked.",
        "172800", kind="float"),
    Key("HARNESS_MODEL_COOLDOWN_S", "1800",
        "Cooldown applied to a rate-limited engine in the model-call chain when it gives no "
        "retry-after.",
        "1800", kind="int"),
)
_BY_NAME: Dict[str, Key] = {k.name: k for k in KEYS}
#: Registered names that another program sets (not ``HARNESS_*``). Always ``env_only``: they describe
#: the running process, so an env file must not be able to fake them.
FOREIGN = frozenset({"CLAUDE_CODE_ENTRYPOINT"})

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def key(name: str) -> Key:
    """The registered key; ``KeyError`` for an unregistered name (register it in :data:`KEYS`)."""
    try:
        return _BY_NAME[name]
    except KeyError:
        raise KeyError("config key %r is not registered in harness.core.config.KEYS" % name) from None


def parse_env_file(text: str) -> Dict[str, str]:
    """``KEY=value`` lines -> dict. Pure. Malformed lines are ignored (``unknown`` reports names)."""
    out: Dict[str, str] = {}
    for raw in (text or "").splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        m = _LINE.match(s)
        if not m:
            continue
        name, val = m.group(1), m.group(2)
        q = re.match(r"""^(['"])(.*?)\1(?:\s+#.*)?$""", val) if val[:1] in ("'", '"') else None
        if q:
            val = q.group(2)
        elif " #" in val:
            val = val.split(" #", 1)[0].rstrip()
        out[name] = val
    return out


class Config:
    """Resolved values. Typed getters convert and raise ``ValueError`` naming the key on garbage."""

    def __init__(self, values: Mapping[str, str], *, source: Optional[Mapping[str, str]] = None,
                 unknown: Tuple[str, ...] = ()):
        self._values = dict(values)
        self.source = dict(source or {})       # name -> "env" | "<env file path>" | "default"
        self.unknown = tuple(unknown)          # names in the env file that are not registered

    def raw(self, name: str) -> str:
        k = key(name)
        return self._values.get(name, k.default)

    def str(self, name: str) -> str:
        return self.raw(name)

    def int(self, name: str) -> int:
        v = self.raw(name)
        try:
            return int(v)
        except ValueError:
            raise ValueError("%s=%r is not an integer" % (name, v)) from None

    def float(self, name: str) -> float:
        v = self.raw(name)
        try:
            return float(v)
        except ValueError:
            raise ValueError("%s=%r is not a number" % (name, v)) from None

    def path(self, name: str) -> str:
        v = self.raw(name)
        return os.path.expanduser(v) if v else ""

    def paths(self, name: str) -> List[str]:
        return [os.path.expanduser(p) for p in self.raw(name).split(os.pathsep) if p.strip()]


def env_file_path(environ: Mapping[str, str]) -> str:
    explicit = environ.get("HARNESS_ENV_FILE", "")
    return os.path.expanduser(explicit) if explicit else os.path.join(CHECKOUT_ROOT, ".env")


def resolve(environ: Mapping[str, str], file_values: Mapping[str, str], file_label: str = "env file") -> Config:
    """Pure merge of the three sources (see module docstring)."""
    values: Dict[str, str] = {}
    source: Dict[str, str] = {}
    for k in KEYS:
        if k.name in environ:
            values[k.name], source[k.name] = environ[k.name], "env"
        elif k.name in file_values and not k.env_only:
            values[k.name], source[k.name] = file_values[k.name], file_label
        else:
            source[k.name] = "default"
    unknown = tuple(sorted(n for n in file_values if n not in _BY_NAME))
    return Config(values, source=source, unknown=unknown)


def load(environ: Optional[Mapping[str, str]] = None) -> Config:
    """Read the process environment (or ``environ``) plus the env file, if any."""
    env = os.environ if environ is None else environ
    path = env_file_path(env)
    try:
        with open(path, encoding="utf-8") as f:
            file_values = parse_env_file(f.read())
    except FileNotFoundError:
        file_values = {}
    return resolve(env, file_values, file_label=path)


def child_env(*, drop: Sequence[str] = (), drop_prefixes: Sequence[str] = (),
              set_: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    """A copy of the process environment for a child process, minus ``drop`` / ``drop_prefixes``,
    plus ``set_``. The one sanctioned way for other modules to shape a child's environment (they
    never read ``os.environ`` themselves)."""
    env = {k: v for k, v in os.environ.items() if k not in drop and not k.startswith(tuple(drop_prefixes))}
    env.update(set_ or {})
    return env


def private_path(cfg: Config, name: str) -> str:
    """A file inside ``HARNESS_PRIVATE_DIR``."""
    return os.path.join(cfg.path("HARNESS_PRIVATE_DIR"), name)


def render_env_example() -> str:
    """The text of ``.env.example`` (a test keeps the file equal to this)."""
    out = ["# Configuration for agent-dev-harness. GENERATED by `python -m harness config --example`;",
           "# edit harness/core/config.py (KEYS) instead, then regenerate.",
           "#",
           "# Copy to `.env` at the checkout root (or point HARNESS_ENV_FILE at a copy) and change what",
           "# you need. Each assignment below is the DEFAULT, so an unedited copy changes nothing.",
           "# The process environment always wins over this file.",
           "# Never put real secrets, private host names or private paths in a committed file.", ""]
    for k in KEYS:
        out.append("# %s" % k.name)
        words, line = k.help.split(), "#  "
        for w in words:
            if len(line) + len(w) + 1 > 100:
                out.append(line.rstrip())
                line = "#  "
            line += w + " "
        out.append(line.rstrip())
        out.append("#  Example: %s" % k.example)
        if k.env_only:
            out.append("#  (process environment only - an env file cannot set this)")
            out.append("# %s=%s" % (k.name, k.default))
        else:
            out.append("%s=%s" % (k.name, k.default))
        out.append("")
    return "\n".join(out)


def load_path() -> str:
    """The executable search path of this process (written into generated service files)."""
    return os.environ.get("PATH", os.defpath)
