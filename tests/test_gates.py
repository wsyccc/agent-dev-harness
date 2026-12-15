import pytest

from harness.gates import gatebypass, pipeverdict, shellsplit

pytestmark = pytest.mark.guard

NV = "--no-" + "verify"  # spelled in two halves so this file does not trip hook scanners in other repos


# ── shellsplit ─────────────────────────────────────────────────────────────────────────────────
def test_stream_keeps_fd_redirection_in_word():
    s = shellsplit.stream("git push 2>&1 | tail -5 && echo ok")
    assert s == [("seg", ["git", "push", "2>&1"]), ("op", "|"), ("seg", ["tail", "-5"]),
                 ("op", "&&"), ("seg", ["echo", "ok"])]


def test_quotes_and_prefix():
    env, toks = shellsplit.split_prefix(shellsplit.segments("HUSKY=0 env A='x y' git commit -m \"a; b\"")[0])
    assert env == {"HUSKY": "0", "A": "x y"} and toks == ["git", "commit", "-m", "a; b"]


def test_heredoc_is_a_lex_error():
    with pytest.raises(shellsplit.LexError):
        shellsplit.stream("cat <<EOF\nx\nEOF")


# ── gatebypass ─────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("cmd", [
    "git push " + NV,
    "git commit -n -m wip",
    "cd x && git commit " + NV + " -m 'msg'",
    "HUSKY=0 git push origin HEAD",
    "SKIP=lint git commit -m x",
    "HUSKY=$X git push",                         # unknown value -> judged as disabling
    "export HUSKY=0; git push",
    "git -c core.hooksPath=/dev/null commit -m x",
    "git -C repo -c core.hooksPath=/tmp/none push",
    "git --config-env=core.hooksPath=EMPTY push",
    "GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null GIT_CONFIG_COUNT=1 git push",
    "git config core.hooksPath /dev/null",          # persistent redirection
    "git config --local core.hooksPath .git/hooks",
    "git config --unset core.hooksPath",
    "git config unset core.hooksPath",
    "git -C repo config set core.hookspath elsewhere",
    "git config --remove-section core",
    "git config --rename-section core old",
    "git config include.path /tmp/other.gitconfig",          # an included file can set hooksPath
    "git config --add includeIf.gitdir:~/.path /tmp/x.cfg",
    "git -c include.path=/tmp/x.cfg push",                    # per-invocation include
    "git --config-env=include.path=CFG commit -m x",
    "git -c includeIf.onbranch:main.path=/tmp/x push",
    "GIT_CONFIG_KEY_0=include.path GIT_CONFIG_VALUE_0=/tmp/x GIT_CONFIG_COUNT=1 git push",
    "GIT_CONFIG_PARAMETERS=\"'include.path'='/tmp/x'\" git push",
    "git config core.hooksPath get",                          # sets the path to a dir named "get"
    "git config core.hooksPath list",
    "HUSKY=0; git push",                                      # bare assignment of an exported var
    "declare -x HUSKY=0; git push",
    "typeset -x SKIP=lint; git commit -m x",
    "bash -c 'git push " + NV + "'",
    "sh -c \"HUSKY=0 git commit -m x\"",
    "eval git push " + NV,
    "git config alias.p \"-c core.hooksPath=/tmp/x push\"",    # aliases expand to a bypass
    "git config --global alias.p 'push " + NV + "'",
    "git config alias.p '!git push " + NV + "'",
    "git -c alias.p='-c core.hooksPath=/tmp/x push' p",
    "git --config-env=alias.p=VAR p",
    "git p " + NV,                                            # an unknown word may be an alias
    "git push " + NV[:-1],                                     # git accepts unique option prefixes
    "git commit -nm x",                                       # bundled short flags
    "git send-pack origin main",                              # pushes without running hooks
    "git merge " + NV + " topic",
])
def test_bypass_detected(cmd):
    assert gatebypass.hits(cmd), cmd


@pytest.mark.parametrize("cmd", [
    "git push",
    "git push -n",                                # --dry-run, not a hook bypass
    "git commit -m 'the message may mention " + NV + "'",
    "HUSKY=0 npm test",                           # not a push/commit
    "HUSKY=1 git push",
    "git log " + NV,                              # not a gated verb
    "echo git push " + NV,
    "git config core.hooksPath githooks",           # the repo's own hooks directory
    "git config core.hooksPath",                    # a read
    "git config --get core.hooksPath",
    "git config get core.hooksPath",
    "git config user.name Dev",
    "git config --list",
    "X=1; git status",
    "bash -c 'git status'",
    "git config alias.st status",
    "git -c alias.st=status st",
    "git config --get alias.p",
    "git commit -mn",                                         # -m takes "n" as its value
    "git commit -am x",
    "git merge topic",
])
def test_bypass_allowed(cmd):
    assert gatebypass.hits(cmd) == [], cmd


def test_allowed_hooks_paths_is_configurable():
    assert gatebypass.hits("git config core.hooksPath .husky", allowed_hooks_paths=(".husky",)) == []
    assert gatebypass.hits("git config core.hooksPath githooks", allowed_hooks_paths=(".husky",))


def test_describe_mentions_token():
    text = gatebypass.describe(gatebypass.hits("git push " + NV))
    assert NV in text and "never skipped" in text


# ── pipeverdict ────────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("cmd,family", [
    ("git push origin HEAD 2>&1 | tail -40", "rc_only"),
    ("git -C repo push | grep -v x | tail", "rc_only"),
    ("npm run build | tail", "rc_only"),
    ("pytest -q | head -20", "tail_verdict"),
    ("python3 -m pytest tests | head", "tail_verdict"),
    ("git rebase origin/main | tail -1 && git push", "gates_next"),
    ("(git pull --rebase | tail -3) && make", "gates_next"),
])
def test_swallowed(cmd, family):
    hits = pipeverdict.swallowed_rc(cmd)
    assert hits and hits[0]["family"] == family, cmd


@pytest.mark.parametrize("cmd", [
    "pytest -q | tail -20",                       # verdict line kept
    "pytest -q | grep -E '^E ' | head",           # author chose a filter
    "git push 2>&1 | tee push.log",               # output kept on disk
    "git push | grep -q rejected",                # predicate pipeline
    "set -o pipefail; git push | tail",
    "set -euo pipefail; git push | tail",
    "git rebase main | tail -1",                  # nothing gated on it
    "git push --help | head",
    "git push",
])
def test_not_swallowed(cmd):
    assert pipeverdict.swallowed_rc(cmd) == [], cmd


@pytest.mark.parametrize("cmd", [
    "if true; then git push --no-verify; fi",
    "{ git push --no-verify; }",
    "! git commit -n -m x",
    "while true; do HUSKY=0 git push; done",
    "bash -lc 'git push --no-verify'",
    "bash -l -c 'git push --no-verify'",
    "bash -o pipefail -c 'git push --no-verify'",
    "bash --rcfile /dev/null -c 'git push --no-verify'",
    "bash -O extglob -c 'git commit -n -m x'",
    "bash -eo pipefail -c 'git push --no-verify'",
    "bash -c -o pipefail 'git push --no-verify'",
    "zsh --emulate sh -c 'git push --no-verify'",          # an option the gate does not know
    "bash --norc --posix -c 'git commit -n -m x'",
    "bash -c 'echo ok' _ 'git push --no-verify'",          # positional words are judged too
    "zsh --emulate \"'\" -c 'git push --no-verify'",        # an unlexable option value is skipped
    "bash -c 'git push \"$@\"' _ --no-verify",               # the script forwards its arguments
    "sh -c 'git commit $1 -m x' sh -n",
    "timeout 600 git push --no-verify",
    "timeout -s KILL 600 git push --no-verify",
    "nice -n 5 git push --no-verify",
    "nice -5 git commit -n -m x",
    "timeout 600 bash -c 'git push --no-verify'",
    "echo x | xargs -n 1 git push --no-verify",
    "env -S 'git push --no-verify'",
    "sudo -u dev git push --no-verify",
    "sudo -iu dev git push --no-verify",
    "echo x | xargs -0I {} git push --no-verify",
    "env -S\"git push --no-verify\"",
    "env -iS 'git push --no-verify'",
    "gtimeout 60 git push --no-verify",
    "bash -c 'git push $0' --no-verify",
    "timeout -k10s 600 git push --no-verify",               # an attached value is not a bundle
    "sudo -uroot git push --no-verify",
    "env -uHUSKY git push --no-verify",
    "caffeinate -dimst 3600 git push --no-verify",
    "env --split-string='git push --no-verify'",
    "ionice -t git push --no-verify",                        # -t is a flag, not an option value
    "ionice -c3 -t git push --no-verify",
])
def test_bypass_behind_reserved_words_and_bundled_shell_flags(cmd):
    assert gatebypass.hits(cmd)


@pytest.mark.parametrize("cmd,hit", [
    ("python -m harness push --no-verify origin HEAD:main", True),
    (".venv/bin/python -m harness push --no-ver origin HEAD:main", True),
    ("GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/tmp/x "
     "python3 -m harness push origin HEAD:main", True),
    ("HUSKY=0 python -m harness.prepush.testfirst origin HEAD:main", True),
    ("HUSKY=0 python3 -mharness push origin HEAD:main", True),
    ("HUSKY=0 python3 -m harness.__main__ push origin HEAD:main", True),
    ("HUSKY=0 python3 -X dev -m harness push origin HEAD:main", True),
    ("HUSKY=0 python3 -Bm harness push origin HEAD:main", True),
    ("HUSKY=0 python3 -Esm harness push origin HEAD:main", True),
    ("HUSKY=0 python3 -W default -m harness push origin HEAD:main", True),
    ("HUSKY=0 python3 -Wdefault -m harness push origin HEAD:main", True),
    ("python -m harness push origin HEAD:main", False),
    ("HUSKY=0 python3 -c 'import harness' -m harness push", False),
    ("python script.py -m harness push --no-verify", False),
    ("python -m harness hold add HEAD --reason x --no-verify", False),
    ("python -m pytest --no-verify", False),
])
def test_harness_push_is_judged_like_git_push(cmd, hit):
    assert bool(gatebypass.hits(cmd)) is hit, cmd


def test_shell_c_command_only_for_a_real_c_flag():
    assert gatebypass.shell_c_command(["bash", "script.sh"]) is None
    assert gatebypass.shell_c_commands(["bash", "script.sh", "-c"]) == ["script.sh"]   # judged, harmless
    assert gatebypass.shell_c_command(["zsh", "-ec", "x"]) == "x"
    assert gatebypass.shell_c_commands(["zsh", "--emulate", "sh", "-c", "y"]) == ["sh", "y"]
    assert gatebypass.shell_c_command(["git", "-c", "x"]) is None
    assert gatebypass.shell_c_command(["bash", "-o", "pipefail", "script.sh"]) is None
    assert gatebypass.shell_c_command(["bash", "+O", "extglob", "-c", "y"]) == "y"


@pytest.mark.parametrize("cmd", [
    "bash -c 'echo hi' name arg", "sh -c 'make test' -- x", "timeout 600 git push origin HEAD:main",
    "nice -n 5 make", "bash -c 'git push \"$@\"' _ origin HEAD:main", "xargs -n 1 echo",
    "bash -c 'echo \"$1\"' _ -n", "sh -c 'head -n 5 \"$1\"' _ -n", "sh -c 'sort \"$@\"' _ -rn f",
    "bash -c 'git push \"$@\"' _ -n", "bash -c 'git log \"$@\"' _ --no-verify", "nice -n5 make",
    "sudo -u x make", "env -i PATH=/usr/bin make", "xargs -0 -r rm",
    "bash -c 'git commit -m \"$*\"' _ fix the -n flag",          # "$*" is one word: a message
])
def test_wrappers_and_positional_words_do_not_over_block(cmd):
    assert gatebypass.hits(cmd) == [], cmd


def test_env_bypasses_on_a_real_environment():
    assert gatebypass.env_bypasses({"LANG": "C.UTF-8", "HUSKY": "", "GIT_CONFIG_KEY_0": "user.name",
                                    "GIT_CONFIG_VALUE_0": "Dev"}) == []
    assert gatebypass.env_bypasses({"GIT_CONFIG_PARAMETERS": "'core.hookspath'='githooks' 'color.ui'='auto'"}) == []
    assert gatebypass.env_bypasses({"GIT_CONFIG_KEY_3": "core.hooksPath", "GIT_CONFIG_VALUE_3": "githooks"}) == []
    assert gatebypass.env_bypasses({"HUSKY": "0"}) == ["HUSKY=0"]
    assert gatebypass.env_bypasses({"GIT_CONFIG_PARAMETERS": "'core.hookspath'='/tmp/x'"})
    assert gatebypass.env_bypasses({"GIT_CONFIG_KEY_0": "include.path", "GIT_CONFIG_VALUE_0": "/tmp/c"})
    assert gatebypass.env_bypasses({"GIT_CONFIG_PARAMETERS": "'core.hooksPath=/tmp/x'"})     # older form
    assert gatebypass.env_bypasses({"GIT_CONFIG_PARAMETERS": "'core.hooksPath=githooks'"}) == []
