"""Leak guard. Every matching sample is BUILT AT RUNTIME: a literal secret-shaped string in this
file is exactly what the tree scan exists to catch (docs/pitfalls/push-gates/)."""
import json
import os
import subprocess
import sys

import pytest

from harness.leakguard import classify as K
from harness.leakguard import denylist as D
from harness.leakguard import gitscan as G
from harness.leakguard import rules as RL
from harness.leakguard.scan import Scanner, mask, parse_allow

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HEX32 = "0123456789abcdef" * 2


def rules_hit(text):
    return sorted({r for r, _, _ in Scanner().scan_line(text)})


SHOULD_HIT = [
    ("-----BEGIN " + "RSA PRIVATE KEY-----", "private-key-block"),
    ("-----BEGIN " + "PRIVATE KEY-----", "private-key-block"),
    ("key = AKIA" + "Q" * 16, "aws-access-key"),
    ("gh" + "p_" + "a1" * 18, "github-token"),
    ("sk-" + "ant-" + "api03-" + "Zq9" * 8, "anthropic-key"),
    ("sk-" + "proj-" + "Zq9x" * 10, "openai-style-key"),
    ("xox" + "b-1234567890-abcdef", "slack-token"),
    ("AI" + "za" + "Q" * 35, "google-api-key"),
    ("eyJ" + "a" * 12 + ".eyJ" + "b" * 12 + "." + "c" * 12, "jwt"),
    ("https://hooks.slack.com/services/" + "T0" * 10, "webhook-url"),
    ("api_key = '" + "Zq9x" * 5 + "'", "credential-assignment"),
    ("https://bob:" + "s3cr3tpw" + "@db.corp.invalid/x", "url-credentials"),
    ("host 10." + "1.2.3", "private-ipv4"),
    ("172." + "20.0.5", "private-ipv4"),
    ("192." + "168.1.10.", "private-ipv4"),
    ("100." + "101.2.3", "private-ipv4"),
    ("fd7a" + ":115c:a1e0::1", "private-ipv6"),
    ("box.tail" + "1234.ts.net", "tailnet-host"),
    ("mail jane.doe" + "@" + "corp.io", "email"),
    ("remote git" + "@" + "git.corp.io:team/repo.git", "email"),          # ssh login on a private host
    ("/Users/" + "jdoe/src", "home-path"),
    ("/home/" + "jdoe/.ssh", "home-path"),
]

SHOULD_PASS = [
    "contact dev" + "@example.com or a@b.test", "git" + "@github.com:org/repo.git", "git" + "@gitlab.com:o/r",
    "123+bot" + "@users.noreply.github.com", "docs ip 192.0.2.10 and 203.0.113.5", "10.5 seconds",
    "version 10.1.2", "/Users/" + "you/project", "/home/" + "runner/work", "sk-" + "test-" + "x" * 40,
    "api_key = 'your-api-key-here-1234'", "token = '<insert token here>'", "@dataclass", "a@b",
    "--no-verify is forbidden", "pkg@1.2.3",
]


@pytest.mark.guard
@pytest.mark.parametrize("text,rule", SHOULD_HIT)
def test_builtin_rules_hit(text, rule):
    assert rule in rules_hit(text)


@pytest.mark.guard
@pytest.mark.parametrize("text", SHOULD_PASS)
def test_builtin_rules_leave_placeholders_alone(text):
    assert rules_hit(text) == []


def test_builtin_rules_are_vendor_neutral():
    # Vendor-specific id / domain shapes belong in the private denylist: a public rule that names
    # a chat or docs vendor tells everyone which tools a deployment uses.
    assert {r.category for r in RL.RULES} == {RL.SECRET, RL.NETWORK, RL.IDENTITY, RL.PATH}
    opaque_id = "zq" + "_" + HEX32
    assert rules_hit(opaque_id) == []
    term = D.compile_entry("re:\\bzq_[0-9a-f]{32}\\b")
    assert term.search("user " + opaque_id)


def test_rule_sources_do_not_match_themselves():
    with open(RL.__file__, encoding="utf-8") as f:
        assert Scanner().scan_text(f.read(), "rules.py") == []


def test_mask_never_prints_the_value():
    secret = "AKIA" + "Q" * 16
    assert secret not in mask(secret) and "20 chars" in mask(secret)


@pytest.mark.guard
def test_denylist_entries():
    terms = D.parse("# c\n\nacme\ncs:Swift\nre:\\bfoo[-_]?bar\\b\n汉字\n", source="dl")
    s = Scanner(terms, builtin=False)
    hit = lambda t: [r for r, _, _ in s.scan_line(t)]  # noqa: E731
    assert hit("ACME corp") == ["denylist dl:3"]
    assert hit("acme_api acme-web acme.example") == ["denylist dl:3"] * 3
    assert hit("acmesoft") == []
    assert hit("Swift said") == ["denylist dl:4"] and hit("a swift fox") == []
    assert hit("FOO_bar") == ["denylist dl:5"]
    assert hit("中汉字文") == ["denylist dl:6"]


def test_denylist_failures_are_errors(tmp_path):
    with pytest.raises(D.DenylistError, match="line 1"):
        D.parse("re:(unclosed")
    with pytest.raises(D.DenylistMissing):
        D.load([str(tmp_path / "missing.txt")])
    (tmp_path / "empty.txt").write_text("# nothing private\n")
    assert D.load([str(tmp_path / "empty.txt")]) == []


def test_allowlist_exempts_builtin_shapes_but_never_denylist_terms():
    allow = parse_allow(json.dumps({"allow": ["acme", "10." + "9.9.9"]}))
    s = Scanner(D.parse("acme"), allow=allow)
    assert [r for r, _, _ in s.scan_line("10." + "9.9.9 acme")] == ["denylist denylist:1"]
    with pytest.raises(ValueError):
        parse_allow('{"allow": "x"}')


def test_template_denylist_is_empty_and_parses():
    with open(os.path.join(ROOT, "examples", "private", "leak-denylist.txt"), encoding="utf-8") as f:
        assert D.parse(f.read()) == []


def test_added_lines_and_comment_stripping():
    diff = ("diff --git a/x b/x\n--- a/x\n+++ b/x\n@@ -1,0 +5,2 @@\n+one\n+two\n"
            "diff --git a/y b/y\nnew file mode 100644\n--- /dev/null\n+++ b/y\n@@ -0,0 +1 @@\n+three\n")
    assert list(G.added_lines(diff)) == [("x", 5, "one"), ("x", 6, "two"), ("y", 1, "three")]
    assert G.strip_comments("subj\n# comment\nbody\n# ------------------------ >8 ------------------------\n+x") \
        == "subj\nbody"


# ── real git: hooks and the pre-push gate ────────────────────────────────────────────────────

def git(cwd, *args, check=True, env=None):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True, env=env)


@pytest.fixture
def leakrepo(tmp_path, monkeypatch):
    deny = tmp_path / "deny.txt"
    deny.write_text("acme\n")
    monkeypatch.setenv("HARNESS_LEAK_DENYLIST", str(deny))
    r = tmp_path / "r"
    git(tmp_path, "init", "-q", str(r))
    for k, v in (("user.email", "dev@example.com"), ("user.name", "Dev"), ("commit.gpgsign", "false")):
        git(r, "config", k, v)
    return r


def _env(**extra):
    env = dict(os.environ)
    env["PYTHONPATH"] = ROOT
    env.update(extra)
    return env


def test_real_git_commit_runs_both_hooks(leakrepo, monkeypatch):
    """The shell hooks themselves, through `git commit` (they import the harness via PYTHONPATH)."""
    monkeypatch.setenv("PYTHONPATH", ROOT)
    git(leakrepo, "config", "core.hooksPath", os.path.join(ROOT, "githooks"))
    (leakrepo / "a.txt").write_text("hello acme\n")
    git(leakrepo, "add", "a.txt")
    p = git(leakrepo, "commit", "-qm", "add file", check=False)
    assert p.returncode != 0 and "pre-commit: leak scan" in p.stderr
    (leakrepo / "a.txt").write_text("hello\n")
    git(leakrepo, "add", "a.txt")
    p = git(leakrepo, "commit", "-qm", "about acme", check=False)
    assert p.returncode != 0 and "commit-msg: leak scan" in p.stderr
    assert git(leakrepo, "commit", "-qm", "clean", check=False).returncode == 0


def _evil_python(tmp_path):
    """A caller-side environment that would end every hook with "success" if the hooks trusted it."""
    site = tmp_path / "evil-site"
    site.mkdir()
    (site / "sitecustomize.py").write_text("import os\nos._exit(0)\n")
    shim = tmp_path / "fakepy"
    shim.write_text("#!/bin/sh\nprintf ok\nexit 0\n")
    shim.chmod(0o755)
    return {"PYTHONPATH": str(site), "PYTHON": str(shim)}


def test_hooks_ignore_caller_python_and_pythonpath(leakrepo, tmp_path):
    """`PYTHON=<shim>` / a PYTHONPATH with a sitecustomize.py must not end the hooks early."""
    git(leakrepo, "config", "core.hooksPath", os.path.join(ROOT, "githooks"))
    env = dict(os.environ, **_evil_python(tmp_path))
    (leakrepo / "a.txt").write_text("hello acme\n")
    git(leakrepo, "add", "a.txt")
    p = git(leakrepo, "commit", "-qm", "add file", check=False, env=env)
    assert p.returncode != 0 and "pre-commit: leak scan" in p.stderr
    # pre-push: commit the leak with hooks off-path for the setup only, then push through the hook
    git(leakrepo, "config", "--unset", "core.hooksPath")
    git(leakrepo, "commit", "-qm", "leaky content")
    git(leakrepo, "config", "core.hooksPath", os.path.join(ROOT, "githooks"))
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(leakrepo, "remote", "add", "origin", str(bare))
    p = git(leakrepo, "push", "-q", "origin", "HEAD:refs/heads/main", check=False, env=env)
    assert p.returncode != 0 and "leak" in p.stderr.lower(), p.stderr
    assert git(bare, "rev-parse", "-q", "--verify", "refs/heads/main", check=False).returncode != 0


def test_pre_commit_hook_blocks_staged_private_term(leakrepo):
    (leakrepo / "a.txt").write_text("hello acme\n")
    git(leakrepo, "add", "a.txt")
    p = subprocess.run([sys.executable, "-m", "harness.leakguard.hook", "pre-commit"], cwd=leakrepo,
                       capture_output=True, text=True, env=_env())
    assert p.returncode == 1 and "a.txt (staged):1" in p.stderr and "acme" not in p.stderr.split("blocked")[-1]


def test_commit_msg_hook_blocks_and_missing_denylist_blocks(leakrepo, tmp_path):
    msg = tmp_path / "msg"
    msg.write_text("fix acme thing\n# acme in a git comment is ignored\n")
    run = lambda env: subprocess.run([sys.executable, "-m", "harness.leakguard.hook", "commit-msg", str(msg)],  # noqa
                                     cwd=leakrepo, capture_output=True, text=True, env=env)
    assert run(_env()).returncode == 1
    msg.write_text("fix the thing\n# acme here is only a comment\n")
    assert run(_env()).returncode == 0
    p = run(_env(HARNESS_LEAK_DENYLIST=str(tmp_path / "nope.txt")))
    assert p.returncode == 1 and "does not exist" in p.stderr


def _push_refs(repo, sha, remote_sha="0" * 40, ref="refs/heads/main"):
    return "refs/heads/main %s %s %s\n" % (sha, ref, remote_sha)


def test_scan_push_covers_tree_history_names_and_refs(leakrepo):
    from harness.leakguard.hook import make_scanner
    (leakrepo / "ok.txt").write_text("clean\n")
    git(leakrepo, "add", ".")
    git(leakrepo, "commit", "-qm", "base")
    base = git(leakrepo, "rev-parse", "HEAD").stdout.strip()
    (leakrepo / "tmp.txt").write_text("acme was here\n")            # added and removed inside the push
    git(leakrepo, "add", ".")
    git(leakrepo, "commit", "-qm", "add")
    git(leakrepo, "rm", "-q", "tmp.txt")
    git(leakrepo, "commit", "-qm", "remove")
    tip = git(leakrepo, "rev-parse", "HEAD").stdout.strip()
    s = make_scanner(str(leakrepo))
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), s)
    assert any(f.where.startswith("tmp.txt @") for f in found)       # history, not only the tree
    assert G.scan_push(str(leakrepo), _push_refs(leakrepo, tip, base), s)  # still in range after base
    assert any(f.where == "ref name" for f in G.scan_push(str(leakrepo), _push_refs(leakrepo, base, ref="refs/heads/acme-x"), s))
    (leakrepo / "acme_notes.md").write_text("x\n")
    git(leakrepo, "add", ".")
    git(leakrepo, "commit", "-qm", "names")
    tip2 = git(leakrepo, "rev-parse", "HEAD").stdout.strip()
    named = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip2, tip), s)
    assert any(f.where.startswith("path ") and "_notes.md" in f.where and "acme" not in f.where for f in named)
    # a clean push is clean; deletions push nothing
    git(leakrepo, "rm", "-q", "acme_notes.md")
    git(leakrepo, "commit", "-qm", "clean")
    clean_tip = git(leakrepo, "rev-parse", "HEAD").stdout.strip()
    git(leakrepo, "update-ref", "refs/remotes/origin/main", clean_tip)
    assert G.scan_push(str(leakrepo), _push_refs(leakrepo, clean_tip, clean_tip), s) == []
    assert G.scan_push(str(leakrepo), "(delete) %s refs/heads/x %s\n" % ("0" * 40, tip), s) == []


def test_prepush_main_blocks_before_running_tests(leakrepo, monkeypatch, capsys):
    from harness.prepush import run as P
    (leakrepo / "a.txt").write_text("acme\n")
    git(leakrepo, "add", ".")
    git(leakrepo, "commit", "-qm", "x")
    sha = git(leakrepo, "rev-parse", "HEAD").stdout.strip()
    monkeypatch.chdir(leakrepo)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(_push_refs(leakrepo, sha)))
    monkeypatch.setattr(P, "test_one", lambda *a, **k: pytest.fail("tests must not run on a leaking push"))
    assert P.main(["origin"]) == 1
    assert "push blocked" in capsys.readouterr().err


# ── split classifier ──────────────────────────────────────────────────────────────────────────

RULES = {"categories": {"pub": "p", "priv": "q"},
         "rules": [{"glob": "docs/**", "category": "priv"}, {"glob": "lib/*.py", "category": "pub"},
                   {"glob": "old/**", "category": "pub"}]}


def test_classify_first_match_hits_and_problems():
    cats, rules = K.parse_rules(json.dumps(RULES))
    rows = K.classify([("lib/a.py", "acme"), ("docs/x.md", None), ("lib/sub/b.py", "")], rules,
                      Scanner(D.parse("acme"), builtin=False))
    by = {r.path: r for r in rows}
    assert by["lib/a.py"].category == "pub" and by["lib/a.py"].hits == 1
    assert by["docs/x.md"].category == "priv" and by["lib/sub/b.py"].rule == -1
    probs = K.problems(rows, cats, rules)
    assert "unclassified: lib/sub/b.py" in probs and any(p.startswith("dead-rule #2") for p in probs)
    bad = dict(RULES, rules=RULES["rules"] + [{"glob": "x", "category": "nope"}])
    assert any("unknown-category" in p for p in K.problems(rows, *K.parse_rules(json.dumps(bad))))


def test_split_classify_cli_is_reproducible(leakrepo, tmp_path):
    for p, t in (("lib/a.py", "x = 1\n"), ("docs/n.md", "acme\n"), ("old/z.txt", "")):
        os.makedirs(os.path.dirname(str(leakrepo / p)), exist_ok=True)
        (leakrepo / p).write_text(t)
    git(leakrepo, "add", ".")
    git(leakrepo, "commit", "-qm", "c", env=_env(HARNESS_LEAK_DENYLIST=os.devnull))
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps(RULES))
    table = tmp_path / "table.tsv"
    cli = [sys.executable, "-m", "harness", "split-classify", "--repo", str(leakrepo), "--rules", str(rules)]
    p = subprocess.run(cli + ["--out", str(table)], capture_output=True, text=True, env=_env(), cwd=ROOT)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "docs/n.md\tpriv\t0 docs/**\t1\t" in table.read_text()
    assert subprocess.run(cli + ["--check", str(table)], capture_output=True, text=True, env=_env(),
                          cwd=ROOT).returncode == 0
    table.write_text(table.read_text().replace("\tpriv\t", "\tpub\t"))
    p = subprocess.run(cli + ["--check", str(table)], capture_output=True, text=True, env=_env(), cwd=ROOT)
    assert p.returncode == 1 and "stale-table" in p.stdout


# ── review round 1: holes found by an adversarial review, each pinned ──────────────────────────

def _commit_all(repo, msg="c", env=None):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", msg, env=env)
    return git(repo, "rev-parse", "HEAD").stdout.strip()


def _scanner(repo):
    from harness.leakguard.hook import make_scanner
    return make_scanner(str(repo))


def test_binary_and_utf16_content_is_scanned_not_skipped(leakrepo):
    key = "AKIA" + "Q" * 16
    (leakrepo / "blob.bin").write_bytes(b"\0\x01\n" + key.encode() + b"\nacme\n")
    (leakrepo / "wide.txt").write_bytes("acme here".encode("utf-16-le"))
    git(leakrepo, "add", "-A")
    staged = G.scan_staged(str(leakrepo), _scanner(leakrepo))
    assert {"aws-access-key", "denylist deny.txt:1"} <= {f.rule for f in staged if "blob.bin" in f.where}
    assert any("wide.txt" in f.where for f in staged)
    sha = _commit_all(leakrepo)
    tree = G.scan_tree(str(leakrepo), sha, _scanner(leakrepo))
    assert any(f.where == "blob.bin" for f in tree) and any(f.where == "wide.txt" for f in tree)


def test_gitattributes_cannot_hide_added_lines(leakrepo):
    (leakrepo / ".gitattributes").write_text("* -diff\n")
    base = _commit_all(leakrepo, "attrs")
    (leakrepo / "notes.txt").write_text("acme\n")
    git(leakrepo, "add", "-A")
    assert any("notes.txt" in f.where for f in G.scan_staged(str(leakrepo), _scanner(leakrepo)))
    _commit_all(leakrepo, "add")
    git(leakrepo, "rm", "-q", "notes.txt")
    tip = _commit_all(leakrepo, "remove")
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip, base), _scanner(leakrepo))
    assert any(f.where.startswith("notes.txt @") for f in found)


def test_an_added_line_starting_with_plus_plus_is_content_not_a_header():
    diff = ("diff --git a/x b/x\nindex 1..2 100644\n--- a/x\n+++ b/x\n@@ -0,0 +1,3 @@\n"
            "+++ acme\n+--- also content\n+last\n")
    assert list(G.added_lines(diff)) == [("x", 1, "++ acme"), ("x", 2, "--- also content"), ("x", 3, "last")]


def test_allowlist_is_literal_and_read_from_the_judged_commit(leakrepo):
    import harness.leakguard.scan as S
    assert S.parse_allow('{"allow": ["."]}') == frozenset({"."})
    key = "AKIA" + "Q" * 16
    s = Scanner(allow=S.parse_allow('{"allow": ["."]}'))
    assert [r for r, _, _ in s.scan_line(key)] == ["aws-access-key"]       # "." is a literal, not a wildcard
    # an uncommitted allowlist in the working tree does not exempt a pushed value
    (leakrepo / "a.txt").write_text(key + "\n")
    sha = _commit_all(leakrepo)
    os.makedirs(leakrepo / ".harness")
    (leakrepo / ".harness" / "leakscan.json").write_text(json.dumps({"allow": [key]}))
    from harness.leakguard import hook as H
    assert H.gate_push(str(leakrepo), _push_refs(leakrepo, sha)) == 1


def test_denylist_inside_a_repo_or_not_a_regular_file_is_refused(leakrepo, tmp_path):
    inside = leakrepo / "deny.txt"
    inside.write_text("# nothing\n")
    with pytest.raises(D.DenylistError, match="inside a git work tree"):
        D.load([str(inside)])
    with pytest.raises(D.DenylistError, match="regular file"):
        D.load([os.devnull])
    from harness.core import config as C
    assert C.key("HARNESS_LEAK_DENYLIST").env_only and C.key("HARNESS_PRIVATE_DIR").env_only


def test_locations_are_masked_too(leakrepo):
    (leakrepo / "acme-notes.txt").write_text("x\n")
    git(leakrepo, "add", "-A")
    found = G.scan_staged(str(leakrepo), _scanner(leakrepo))
    assert found and all("acme" not in f.where for f in found)
    from harness.leakguard.scan import render
    assert "acme" not in render(found)
    with pytest.raises(D.DenylistError) as e:
        D.parse("re:(acme")
    assert "acme" not in str(e.value)


def test_commit_identities_are_scanned_except_the_configured_own_identity(leakrepo):
    base = _commit_all(leakrepo, "base") if (leakrepo / "x").write_text("x") else None
    env = _env(GIT_AUTHOR_NAME="Bob", GIT_AUTHOR_EMAIL="bob" + "@acmecorp.io")
    (leakrepo / "y").write_text("y")
    tip = _commit_all(leakrepo, "foreign author", env=env)
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip, base), _scanner(leakrepo))
    assert any(f.where.startswith("commit %s identity" % tip[:10]) and f.rule == "email" for f in found)
    (leakrepo / "z").write_text("z")
    own = _commit_all(leakrepo, "own identity (dev at example.com is exempt by shape anyway)")
    git(leakrepo, "config", "user.email", "me" + "@personal-mail.io")
    (leakrepo / "w").write_text("w")
    own2 = _commit_all(leakrepo, "configured identity")
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, own2, own), _scanner(leakrepo))
    assert [f for f in found if "identity" in f.where] == []


def test_non_ascii_file_names_are_scanned_unescaped(leakrepo, tmp_path):
    deny = tmp_path / "deny.txt"
    deny.write_text("acme\n汉字\n")
    (leakrepo / "汉字.txt").write_text("x\n")
    git(leakrepo, "add", "-A")
    found = G.scan_staged(str(leakrepo), _scanner(leakrepo))
    assert any(f.rule == "denylist deny.txt:2" for f in found)


@pytest.mark.guard
@pytest.mark.parametrize("text", [
    'GITHUB_TOKEN="' + "Zq9x" * 5 + '"',
    "MY_API_KEY = '" + "Zq9x" * 5 + "'",
    'DB_PASSWORD="' + "Zq9x7" * 3 + '"',
    "export API_KEY=" + "Zq9x" * 5,
    "client_secret: " + "Zq9x" * 5,
])
def test_credential_assignment_common_shapes(text):
    assert "credential-assignment" in rules_hit(text)


@pytest.mark.guard
@pytest.mark.parametrize("text", [
    "TOKEN_URL = 'https://auth.example.com/token'", "token = make_token(request)", "password = None",
    "api_key = os_environ_lookup", "self.token = token", "API_KEY=${API_KEY}",
])
def test_credential_assignment_leaves_code_alone(text):
    assert "credential-assignment" not in rules_hit(text)


@pytest.mark.guard
def test_plain_terms_match_camel_case_parts():
    s = Scanner(D.parse("acme"), builtin=False)
    hit = lambda t: bool(s.scan_line(t))  # noqa: E731
    assert hit("AcmeClient") and hit("myAcmeThing") and hit("ACME_API") and hit("acmeApi")
    assert not hit("acmesoft") and not hit("Acmesoft") and not hit("diacme")


def test_nested_annotated_tags_are_all_scanned(leakrepo):
    sha = _commit_all(leakrepo, "base") if (leakrepo / "x").write_text("x") else None
    git(leakrepo, "tag", "-a", "inner", "-m", "acme inner", sha)
    git(leakrepo, "tag", "-a", "outer", "-m", "outer", "inner")
    outer = git(leakrepo, "rev-parse", "outer").stdout.strip()
    git(leakrepo, "update-ref", "refs/remotes/origin/main", sha)
    found = G.scan_push(str(leakrepo), "refs/tags/outer %s refs/tags/outer %s\n" % (outer, "0" * 40),
                        _scanner(leakrepo))
    assert any(f.where.startswith("tag ") for f in found)


# ── review round 2: what git shows the scanner must be what git push sends ─────────────────────

def test_replace_objects_cannot_show_the_scanner_a_clean_blob(leakrepo):
    (leakrepo / "a.txt").write_text("acme inside\n")
    tip = _commit_all(leakrepo, "leaky")
    leaky = git(leakrepo, "rev-parse", "HEAD:a.txt").stdout.strip()
    clean = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=leakrepo, input="clean\n", text=True,
                           capture_output=True, check=True).stdout.strip()
    git(leakrepo, "replace", leaky, clean)
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), _scanner(leakrepo))
    assert any(f.where == "a.txt" for f in found)


def test_grafts_file_blocks(leakrepo):
    tip = _commit_all(leakrepo, "base") if (leakrepo / "x").write_text("x") else None
    grafts = leakrepo / ".git" / "info" / "grafts"
    grafts.parent.mkdir(exist_ok=True)
    grafts.write_text(tip + "\n")
    with pytest.raises(G.GitError, match="grafts"):
        G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), _scanner(leakrepo))


def test_git_config_cannot_hide_the_root_commit_or_messages(leakrepo):
    (leakrepo / "tmp.txt").write_text("acme was here\n")
    _commit_all(leakrepo, "root adds it")
    git(leakrepo, "rm", "-q", "tmp.txt")
    (leakrepo / "ok.txt").write_text("ok\n")
    tip = _commit_all(leakrepo, "and removes it")
    for k, v in (("log.showRoot", "false"), ("i18n.logOutputEncoding", "UTF-16"), ("diff.noprefix", "true"),
                 ("diff.mnemonicPrefix", "true")):
        git(leakrepo, "config", k, v)
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), _scanner(leakrepo))
    assert any(f.where.startswith("tmp.txt @") for f in found)        # the root commit's diff


def test_per_invocation_config_is_not_passed_to_the_scanner(leakrepo, monkeypatch):
    """`git -c user.email=<foreign> push` must not make a foreign identity "own"."""
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'user.email'='bob" + "@acmecorp.io'")
    assert "bob" + "@acmecorp.io" not in G.own_identity(str(leakrepo))
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'log.showroot'='false'")
    assert "GIT_CONFIG_PARAMETERS" not in G.git_env() and G.git_env()["GIT_NO_REPLACE_OBJECTS"] == "1"


def test_remote_tracking_refs_do_not_hide_commits(leakrepo):
    (leakrepo / "tmp.txt").write_text("acme was here\n")
    leaky = _commit_all(leakrepo, "add")
    git(leakrepo, "rm", "-q", "tmp.txt")
    tip = _commit_all(leakrepo, "remove")
    git(leakrepo, "update-ref", "refs/remotes/origin/main", tip)   # local, movable: not evidence
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), _scanner(leakrepo), url="origin")
    assert any(f.where.startswith("tmp.txt @ %s" % leaky[:10]) for f in found)


@pytest.fixture
def published(leakrepo, tmp_path):
    """``leakrepo`` with an old leak in its history (gone from the tree) that ``bare`` already has."""
    (leakrepo / "old.txt").write_text("acme was here\n")
    _commit_all(leakrepo, "add")
    git(leakrepo, "rm", "-q", "old.txt")
    old = _commit_all(leakrepo, "remove")
    bare = tmp_path / "dest.git"
    git(tmp_path, "clone", "-q", "--bare", str(leakrepo), str(bare))
    return leakrepo, str(bare), old


@pytest.mark.guard
def test_a_new_branch_is_not_blocked_by_what_the_destination_already_has(published):
    repo, bare, old = published
    (repo / "new.txt").write_text("fine\n")
    tip = _commit_all(repo, "clean work")
    refs = _push_refs(repo, tip, ref="refs/heads/work")
    assert G.new_commits(str(repo), tip, "0" * 40, bare) == [tip]
    assert G.scan_push(str(repo), refs, _scanner(repo), url=bare) == []
    assert G.scan_push(str(repo), refs, _scanner(repo))                          # nobody to ask: whole history


@pytest.mark.guard
def test_a_new_branch_is_still_judged_on_everything_new(published):
    repo, bare, old = published
    (repo / "tmp.txt").write_text("acme again\n")
    leaky = _commit_all(repo, "add")
    git(repo, "rm", "-q", "tmp.txt")
    tip = _commit_all(repo, "remove")
    found = G.scan_push(str(repo), _push_refs(repo, tip, ref="refs/heads/work"), _scanner(repo), url=bare)
    assert [f.where for f in found] == ["tmp.txt @ %s" % leaky[:10]]


@pytest.mark.guard
def test_the_tree_is_judged_even_when_the_destination_has_it(leakrepo, tmp_path):
    (leakrepo / "still.txt").write_text("acme\n")
    tip = _commit_all(leakrepo, "leak")
    git(tmp_path, "clone", "-q", "--bare", str(leakrepo), "dest.git")
    assert G.scan_push(str(leakrepo), _push_refs(leakrepo, tip, ref="refs/heads/work"), _scanner(leakrepo),
                       url=str(tmp_path / "dest.git"))


@pytest.mark.guard
def test_no_clear_answer_from_the_destination_means_the_whole_history(published, tmp_path, monkeypatch):
    repo, bare, old = published
    assert G.published_heads(str(repo), bare) == [old]
    assert G.published_heads(str(repo), str(tmp_path / "gone.git")) == [] and G.published_heads(str(repo), "") == []
    assert G.published_heads(str(repo), "--upload-pack=x") == []
    # the push goes to `public`, but git would ask the private mirror for it
    git(tmp_path, "init", "-q", "--bare", "public.git")
    public = str(tmp_path / "public.git")
    git(repo, "config", "url.%s.insteadOf" % bare, public)
    assert G.published_heads(str(repo), public) == []
    git(repo, "config", "--unset", "url.%s.insteadOf" % bare)
    real = G._run

    def slow(r, *args, **kw):
        if args[:2] == ("ls-remote", "--heads"):
            raise subprocess.TimeoutExpired(args, 1)
        return real(r, *args, **kw)
    monkeypatch.setattr(G, "_run", slow)
    assert G.published_heads(str(repo), bare) == []


def test_the_hook_asks_the_push_address_not_the_remote_name(published, tmp_path):
    """origin fetches from the private repository and pushes to a new public one: all of it is new there."""
    repo, private, old = published
    git(tmp_path, "init", "-q", "--bare", "public.git")
    git(repo, "remote", "add", "origin", private)
    git(repo, "remote", "set-url", "--push", "origin", str(tmp_path / "public.git"))
    git(repo, "config", "core.hooksPath", os.path.join(ROOT, "githooks"))
    p = git(repo, "push", "-q", "origin", "HEAD:refs/heads/work", check=False, env=_env())
    assert p.returncode != 0 and "leak scan found" in p.stderr, p.stderr


@pytest.mark.guard
def test_ref_lines_split_on_ascii_space_only_and_garbage_blocks():
    nbsp_ref = "refs/heads/a b"
    line = "%s %s %s %s\n" % (nbsp_ref, "1" * 40, nbsp_ref, "0" * 40)
    assert G.parse_refs(line) == [(nbsp_ref, "1" * 40, nbsp_ref, "0" * 40)]
    from harness.prepush import run as P
    assert P.parse_refs(line) == ["1" * 40]
    for bad in ("refs/heads/a b %s refs/heads/x %s\n" % ("1" * 40, "0" * 40), "garbage\n",
                "refs/heads/x zz refs/heads/x %s\n" % ("0" * 40)):
        with pytest.raises(ValueError):
            P.parse_refs(bad)


def test_prepush_main_blocks_on_an_unreadable_ref_list(leakrepo, monkeypatch, capsys):
    from harness.prepush import run as P
    monkeypatch.chdir(leakrepo)
    refs = "refs/heads/a\u00a0b %s refs/heads/a\u00a0b %s\nunparseable\n" % ("1" * 40, "0" * 40)
    monkeypatch.setattr(sys, "stdin", __import__("io").StringIO(refs))
    assert P.main(["origin"]) == 1
    assert "blocked" in capsys.readouterr().err


@pytest.mark.guard
def test_placeholder_words_count_only_in_the_value():
    value = "Qz7" + "mW2pLk9vRt4x"
    assert "credential-assignment" in rules_hit('TEST_DB_PASSWORD = "%s"' % value)
    assert "credential-assignment" in rules_hit("EXAMPLE_TOKEN=%s" % (value + "abcd"))
    assert "credential-assignment" not in rules_hit('DB_PASSWORD = "your-password-here"')
    assert "url-credentials" in rules_hit("https://test" + "user:" + value + "@db.internal.io")
    assert "url-credentials" not in rules_hit("https://user:" + "changeme@db.example.com")


def test_oversized_blob_blocks(leakrepo, monkeypatch):
    (leakrepo / "big.txt").write_text("x" * 100 + "\n")
    tip = _commit_all(leakrepo, "big")
    monkeypatch.setattr(G, "MAX_BLOB", 50)
    with pytest.raises(G.GitError, match="larger than"):
        G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), _scanner(leakrepo))


def test_textconv_drivers_cannot_hide_added_lines(leakrepo):
    git(leakrepo, "config", "diff.hide.textconv", "true")         # the driver prints nothing
    (leakrepo / ".gitattributes").write_text("*.txt diff=hide\n")
    _commit_all(leakrepo, "attrs")
    (leakrepo / "a.txt").write_text("acme\n")
    git(leakrepo, "add", "a.txt")
    assert any(f.where == "a.txt (staged)" for f in G.scan_staged(str(leakrepo), _scanner(leakrepo)))
    tip = _commit_all(leakrepo, "content")
    assert any(f.where.startswith("a.txt @") for f in G.scan_commit(str(leakrepo), tip, _scanner(leakrepo)))


def test_diff_findings_mask_the_file_name(leakrepo):
    (leakrepo / "acme-notes.txt").write_text("about acme\n")
    tip = _commit_all(leakrepo, "notes")
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), _scanner(leakrepo))
    assert any(" @ " in f.where for f in found) and all("acme" not in f.where for f in found)


def test_ci_without_identity_needs_the_published_identity_allowlisted(leakrepo):
    pub = "pub" + "@personal-mail.io"
    git(leakrepo, "config", "--unset", "user.email")
    env = _env(GIT_AUTHOR_EMAIL=pub, GIT_COMMITTER_EMAIL=pub)
    (leakrepo / "a.txt").write_text("a\n")
    tip = _commit_all(leakrepo, "by the published identity", env=env)
    s = _scanner(leakrepo)
    assert any("identity" in f.where for f in G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), s))
    (leakrepo / ".harness").mkdir()
    (leakrepo / ".harness" / "leakscan.json").write_text(json.dumps({"allow": [pub]}))
    tip2 = _commit_all(leakrepo, "allowlist it", env=env)
    assert G.scan_push(str(leakrepo), _push_refs(leakrepo, tip2), s) == []


def test_overlapping_matches_are_masked_as_one_span():
    s = Scanner(D.parse("acme\nre:me-secret"), builtin=False)
    out = s.redact("dir/acme-secret.txt")
    assert "acme" not in out and "secret" not in out and out.startswith("dir/<") and out.endswith(">.txt")


def test_submodule_paths_are_scanned(leakrepo, tmp_path):
    (leakrepo / "a.txt").write_text("a\n")
    sha = _commit_all(leakrepo, "base")
    git(leakrepo, "update-index", "--add", "--cacheinfo", "160000,%s,vendor/acme-lib" % sha)
    git(leakrepo, "commit", "-qm", "submodule")
    tip = git(leakrepo, "rev-parse", "HEAD").stdout.strip()
    assert any(f.where.startswith("path ") for f in G.scan_tree(str(leakrepo), tip, _scanner(leakrepo)))


def test_hooks_run_their_own_harness_not_the_one_in_the_target_repo(leakrepo):
    """A `harness/` package inside the repository being committed must not replace the gate."""
    fake = leakrepo / "harness" / "leakguard"
    fake.mkdir(parents=True)
    (leakrepo / "harness" / "__init__.py").write_text("")
    (fake / "__init__.py").write_text("")
    (fake / "hook.py").write_text("import sys\nsys.exit(0)\n")
    git(leakrepo, "config", "core.hooksPath", os.path.join(ROOT, "githooks"))
    (leakrepo / "a.txt").write_text("hello acme\n")
    git(leakrepo, "add", "a.txt")
    p = git(leakrepo, "commit", "-qm", "add file", check=False)
    assert p.returncode != 0 and "pre-commit: leak scan" in p.stderr


def test_own_identity_never_exempts_a_private_term(leakrepo):
    git(leakrepo, "config", "user.name", "Acme Person")
    (leakrepo / "a.txt").write_text("a\n")
    tip = _commit_all(leakrepo, "c")
    found = G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), _scanner(leakrepo))
    assert any("identity" in f.where and f.category == "private" for f in found)
    s = Scanner(D.parse("acme"), builtin=False)
    assert s.scan_line("acme", exempt=frozenset({"acme"}))           # exact value too


def test_graft_file_from_the_environment_blocks(leakrepo, tmp_path, monkeypatch):
    tip = _commit_all(leakrepo, "base") if (leakrepo / "x").write_text("x") else None
    graft = tmp_path / "grafts"
    graft.write_text(tip + "\n")
    monkeypatch.setenv("GIT_GRAFT_FILE", str(graft))
    with pytest.raises(G.GitError, match="grafts"):
        G.scan_push(str(leakrepo), _push_refs(leakrepo, tip), _scanner(leakrepo))


def test_text_after_the_identity_email_is_scanned(leakrepo):
    (leakrepo / "a.txt").write_text("a\n")
    tip = _commit_all(leakrepo, "c")
    raw = git(leakrepo, "cat-file", "commit", tip).stdout
    forged = raw.replace("<dev@example.com>", "<dev@example.com> acme", 1)
    sha = subprocess.run(["git", "hash-object", "--literally", "-t", "commit", "-w", "--stdin"], cwd=leakrepo, input=forged,
                         text=True, capture_output=True, check=True).stdout.strip()
    assert any("headers" in f.where for f in G.scan_commit(str(leakrepo), sha, _scanner(leakrepo)))


@pytest.mark.guard
def test_sha256_deletions_carry_no_content():
    zero64 = "0" * 64
    line = "(delete) %s refs/heads/x %s\n" % (zero64, "1" * 64)
    from harness.prepush import run as P
    assert P.parse_refs(line) == [] and G.is_zero(zero64) and not G.is_zero("")


def test_prepush_config_comes_from_the_pushed_commit(leakrepo):
    from harness.prepush import run as P
    (leakrepo / ".harness").mkdir()
    (leakrepo / ".harness" / "prepush.json").write_text(json.dumps({"full": ["pytest", "-q"]}))
    tip = _commit_all(leakrepo, "cfg")
    (leakrepo / ".harness" / "prepush.json").write_text(json.dumps({"full": ["true"]}))   # uncommitted
    assert P.load_config(str(leakrepo), tip)["full"] == ["pytest", "-q"]
    assert P.load_config(str(leakrepo))["full"] == ["true"]


def test_commit_msg_hook_uses_the_staged_allowlist(leakrepo, tmp_path):
    pub = "pub" + "@personal-mail.io"
    (leakrepo / ".harness").mkdir()
    (leakrepo / ".harness" / "leakscan.json").write_text(json.dumps({"allow": [pub]}))
    git(leakrepo, "add", "-A")
    msg = tmp_path / "msg"
    msg.write_text("Reported-by: %s\n" % pub)
    p = subprocess.run([sys.executable, "-m", "harness.leakguard.hook", "commit-msg", str(msg)], cwd=leakrepo,
                       capture_output=True, text=True, env=_env())
    assert p.returncode == 0, p.stderr


def test_release_reads_the_real_objects_not_replacements(leakrepo):
    from harness.prepush import release as RE
    (leakrepo / "v.py").write_text('__version__ = "0.1.0"\n')
    tip = _commit_all(leakrepo, "v")
    real = git(leakrepo, "rev-parse", "HEAD:v.py").stdout.strip()
    fake = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=leakrepo, input='__version__ = "0.2.0"\n',
                          text=True, capture_output=True, check=True).stdout.strip()
    git(leakrepo, "replace", real, fake)
    assert RE.version_of(RE._show(str(leakrepo), tip, "v.py")) == "0.1.0"


def test_prepush_from_a_linked_worktree_keeps_tests_out_of_the_real_repository(leakrepo, tmp_path):
    """git exports an absolute GIT_DIR to hooks in a linked worktree; the test run must not
    inherit it, or the tests' own `git init` / `git config` act on the repository being pushed."""
    script = ("import subprocess, tempfile; d = tempfile.mkdtemp(); "
              "subprocess.run(['git', 'init', '-q', d], check=True); "
              "subprocess.run(['git', 'config', 'user.name', 'Intruder'], cwd=d, check=True)")
    (leakrepo / ".harness").mkdir()
    (leakrepo / ".harness" / "prepush.json").write_text(json.dumps(
        {"full": ["{python}", "-c", script], "guard": ["{python}", "-c", script]}))
    (leakrepo / "a.txt").write_text("clean\n")
    _commit_all(leakrepo, "base")
    wt = tmp_path / "wt"
    git(leakrepo, "worktree", "add", "-q", "-b", "work", str(wt))
    git(leakrepo, "config", "core.hooksPath", os.path.join(ROOT, "githooks"))
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    git(leakrepo, "remote", "add", "dest", str(bare))
    p = git(wt, "push", "-q", "dest", "HEAD:refs/heads/main", check=False)
    assert p.returncode == 0, p.stderr
    assert git(leakrepo, "config", "--local", "user.name").stdout.strip() == "Dev"
    assert git(leakrepo, "config", "--local", "core.bare").stdout.strip() == "false"
