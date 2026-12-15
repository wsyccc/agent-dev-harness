import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Isolate the suite from the machine's configuration: no `.env` at the checkout root and no
# HARNESS_* values from the developer's shell may change what the tests see. Tests that need a
# value set it themselves (monkeypatch.setenv or an explicit env for a subprocess).
for _k in [k for k in os.environ if k.startswith("HARNESS_")]:
    del os.environ[_k]
os.environ["HARNESS_ENV_FILE"] = os.devnull

# Under a git hook (the pre-push test run) git exports GIT_DIR & co. In a linked worktree they are
# absolute, and every `git` call a test makes in its temporary repository would act on the real
# one. harness.prepush.run drops them for the test run; this is the second layer.
for _k in ("GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CONFIG", "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT",
           "GIT_OBJECT_DIRECTORY", "GIT_DIR", "GIT_WORK_TREE", "GIT_IMPLICIT_WORK_TREE", "GIT_GRAFT_FILE",
           "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS", "GIT_REPLACE_REF_BASE", "GIT_PREFIX", "GIT_SHALLOW_FILE",
           "GIT_COMMON_DIR"):
    os.environ.pop(_k, None)
