"""Plugin resolution: a configured name -> the object that implements a seam.

A seam (``tracker``, ``codehost`` …) is a small ``Protocol`` in the core. Implementations that
talk to a third-party tool are plugins under :mod:`harness.plugins`, or any importable object a
deployment names with a ``module:attribute`` spec. Resolution is lazy: nothing is imported until a
plugin is selected, so a plugin's own dependencies (CLIs, packages) are never a core dependency.

``resolve`` fails loudly: an unknown name or a broken spec raises ``LookupError`` naming the seam,
the value and the built-in choices. There is no fallback to a default plugin — silently talking
to a different tracker than the one configured is worse than not starting.
"""
from __future__ import annotations

import importlib
import inspect
from typing import Any, Dict, Optional

from . import config as C

#: seam -> built-in name -> ``module:attribute``.
BUILTIN: Dict[str, Dict[str, str]] = {
    "tracker": {"local_json": "harness.plugins.tracker.local_json:LocalJsonTracker",
                "github": "harness.plugins.tracker.github_issues:GitHubIssues"},
    "codehost": {"github": "harness.plugins.codehost.github:GitHubCLI",
                 "local": "harness.plugins.codehost.local_git:LocalPullRequests"},
    "notifier": {"log": "harness.plugins.notifier.basic:LogNotifier",
                 "command": "harness.plugins.notifier.basic:CommandNotifier",
                 "webhook": "harness.plugins.notifier.basic:WebhookNotifier"},
}


def spec_for(seam: str, name: str) -> str:
    """Pure: the ``module:attribute`` spec for ``name`` (a built-in name or already a spec)."""
    if seam not in BUILTIN:
        raise LookupError("unknown plugin seam %r (known: %s)" % (seam, ", ".join(sorted(BUILTIN))))
    name = (name or "").strip()
    if name in BUILTIN[seam]:
        return BUILTIN[seam][name]
    if ":" in name and all(name.split(":", 1)):
        return name
    raise LookupError("%s plugin %r is neither a built-in (%s) nor a 'module:attribute' spec"
                      % (seam, name, ", ".join(sorted(BUILTIN[seam]))))


def resolve(seam: str, name: str) -> Any:
    spec = spec_for(seam, name)
    mod_name, attr = spec.split(":", 1)
    try:
        obj: Any = importlib.import_module(mod_name)
        for part in attr.split("."):
            obj = getattr(obj, part)
    except (ImportError, AttributeError) as e:
        raise LookupError("%s plugin %r (%s) cannot be loaded: %s" % (seam, name, spec, e)) from e
    return obj


def make_tracker(cfg: Optional[C.Config] = None):
    """The configured ``IssueTracker``. Built-ins take their settings from ``cfg``; a third-party
    spec must be a zero-argument callable or accept ``cfg``."""
    cfg = cfg or C.load()
    name = cfg.str("HARNESS_TRACKER").strip()     # the same normalisation as spec_for
    cls = resolve("tracker", name)
    if name == "local_json":
        return cls(cfg.path("HARNESS_TRACKER_FILE"))
    if name == "github":
        return cls(cfg.str("HARNESS_SERVICE_REPO"), gh=cfg.str("HARNESS_GH_BIN"),
                   prefix=cfg.str("HARNESS_LABEL_PREFIX"), trusted=cfg.str("HARNESS_TRUSTED_LOGINS").split())
    return _construct(cls, cfg)


def make_codehost(cfg: Optional[C.Config] = None):
    cfg = cfg or C.load()
    name = cfg.str("HARNESS_CODEHOST").strip()
    cls = resolve("codehost", name)
    if name == "github":
        return cls(cfg.str("HARNESS_CODEHOST_LOGIN") or None, gh=cfg.str("HARNESS_GH_BIN"),
                   shared_login=cfg.str("HARNESS_CODEHOST_SHARED_LOGIN").strip() == "1",
                   trusted=cfg.str("HARNESS_TRUSTED_LOGINS").split())
    if name == "local":
        return cls(cfg.path("HARNESS_CODEHOST_FILE"), cfg.path("HARNESS_SERVICE_CHECKOUT"))
    return _construct(cls, cfg)


def make_notifier(cfg: Optional[C.Config] = None):
    cfg = cfg or C.load()
    return _construct(resolve("notifier", cfg.str("HARNESS_NOTIFIER").strip()), cfg)


def _construct(factory: Any, cfg: C.Config) -> Any:
    """Call with ``cfg`` when the factory takes a positional parameter, else with nothing.
    Decided from the signature, not by catching ``TypeError`` (that would hide the factory's own bugs)."""
    try:
        params = list(inspect.signature(factory).parameters.values())
    except (TypeError, ValueError):
        params = []
    takes_cfg = any(p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL) for p in params)
    return factory(cfg) if takes_cfg else factory()
