import os
import re

import pytest

from harness.core import config as C
from harness.core import plugins as PL

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def test_env_example_is_generated_from_the_registry():
    with open(os.path.join(ROOT, ".env.example"), encoding="utf-8") as f:
        assert f.read() == C.render_env_example(), "regenerate: python -m harness config --example > .env.example"


def test_every_key_is_documented_and_typed():
    names = [k.name for k in C.KEYS]
    assert len(names) == len(set(names))
    for k in C.KEYS:
        assert k.help.strip() and k.example.strip() and k.kind in C.KINDS, k.name
        assert k.name.startswith("HARNESS_") or (k.name in C.FOREIGN and k.env_only), k.name


def test_nothing_outside_config_reads_the_environment():
    offenders = []
    for d, _, files in os.walk(os.path.join(ROOT, "harness")):
        for f in files:
            p = os.path.join(d, f)
            if not f.endswith(".py") or p.endswith(os.path.join("core", "config.py")):
                continue
            with open(p, encoding="utf-8") as fh:
                if re.search(r"os\.environ|os\.getenv|getenv\(", fh.read()):
                    offenders.append(os.path.relpath(p, ROOT))
    assert offenders == [], "read configuration through harness.core.config: %s" % offenders


def test_parse_env_file():
    text = "# c\nexport A=1\nB = 'two words'\nC=\"q\"\nD=x # trailing\nnot a line\nE=\"v w\" # note\nF='a#b'\n"
    assert C.parse_env_file(text) == {"A": "1", "B": "two words", "C": "q", "D": "x", "E": "v w", "F": "a#b"}


def test_resolve_precedence_and_unknown_and_env_only():
    cfg = C.resolve({"HARNESS_TRACKER": "from_env"},
                    {"HARNESS_TRACKER": "from_file", "HARNESS_GH_BIN": "gh2", "HARNESS_LEAK_DENYLIST": "/x",
                     "HARNESS_NOPE": "1"})
    assert cfg.str("HARNESS_TRACKER") == "from_env" and cfg.source["HARNESS_TRACKER"] == "env"
    assert cfg.str("HARNESS_GH_BIN") == "gh2"
    assert cfg.raw("HARNESS_LEAK_DENYLIST") == ""   # env-only keys are never taken from a file
    assert cfg.unknown == ("HARNESS_NOPE",)
    assert cfg.int("HARNESS_AGENT_TIMEOUT_S") == 3600


def test_unregistered_key_and_bad_values_are_loud():
    cfg = C.resolve({"HARNESS_AGENT_TIMEOUT_S": "soon"}, {})
    with pytest.raises(KeyError):
        cfg.raw("HARNESS_NOT_A_KEY")
    with pytest.raises(ValueError, match="HARNESS_AGENT_TIMEOUT_S"):
        cfg.int("HARNESS_AGENT_TIMEOUT_S")


def test_paths_and_private_dir():
    cfg = C.resolve({"HARNESS_LEAK_DENYLIST": "~/a%s/b" % os.pathsep, "HARNESS_PRIVATE_DIR": "/p"}, {})
    assert cfg.paths("HARNESS_LEAK_DENYLIST") == [os.path.expanduser("~/a"), "/b"]
    assert C.private_path(cfg, "x") == os.path.join("/p", "x")


def test_load_reads_the_env_file(tmp_path):
    f = tmp_path / "env"
    f.write_text("HARNESS_CLAUDE_BIN=my-claude\n")
    cfg = C.load({"HARNESS_ENV_FILE": str(f)})
    assert cfg.str("HARNESS_CLAUDE_BIN") == "my-claude" and cfg.source["HARNESS_CLAUDE_BIN"] == str(f)


def test_plugin_resolution(tmp_path):
    from harness.plugins.tracker.local_json import LocalJsonTracker
    assert PL.resolve("tracker", "local_json") is LocalJsonTracker
    assert PL.resolve("tracker", "harness.plugins.tracker.local_json:LocalJsonTracker") is LocalJsonTracker
    with pytest.raises(LookupError, match="local_json"):
        PL.resolve("tracker", "jira")
    with pytest.raises(LookupError, match="cannot be loaded"):
        PL.resolve("tracker", "no_such_module_xyz:Thing")
    with pytest.raises(LookupError):
        PL.spec_for("nope", "x")
    cfg = C.resolve({"HARNESS_TRACKER_FILE": str(tmp_path / "t.json")}, {})
    t = PL.make_tracker(cfg)
    assert isinstance(t, LocalJsonTracker) and t.create("x").number == "1"


def test_codehost_plugin_requires_its_login():
    with pytest.raises(ValueError, match="HARNESS_CODEHOST_LOGIN"):
        PL.make_codehost(C.resolve({}, {}))
    h = PL.make_codehost(C.resolve({"HARNESS_CODEHOST_LOGIN": "bot", "HARNESS_GH_BIN": "gh-x"}, {}))
    assert (h.self_login, h.gh) == ("bot", "gh-x")


class _WithCfg:
    def __init__(self, cfg):
        self.cfg = cfg


class _NoArgs:
    def __init__(self):
        self.ok = True


def test_third_party_factories_get_cfg_only_when_they_take_it():
    cfg = C.resolve({}, {})
    assert PL._construct(_WithCfg, cfg).cfg is cfg
    assert PL._construct(_NoArgs, cfg).ok


def test_builtin_names_are_normalised_the_same_way_for_resolution_and_construction(tmp_path):
    # resolve() strips the name; construction used to compare the unstripped one, so " local_json"
    # resolved to the built-in class but was built like a third-party factory (wrong arguments).
    cfg = C.resolve({"HARNESS_TRACKER": " local_json ", "HARNESS_TRACKER_FILE": str(tmp_path / "t.json")}, {})
    t = PL.make_tracker(cfg)
    assert type(t).__name__ == "LocalJsonTracker"
    with pytest.raises(ValueError):
        PL.make_codehost(C.resolve({"HARNESS_CODEHOST": "github "}, {}))   # still demands its login
