# A hook's git environment reaches the tests' own repositories

**Symptom.** The suite is green when run by hand but red inside `pre-push`, and afterwards the
repository being pushed is damaged: `core.bare = true`, a test's `user.name` in its config, test
commits on the current branch, a rewritten index, stray tags, replace refs, a moved
remote-tracking ref. Only when pushing from a **linked worktree**.

**Cause.** Git exports `GIT_DIR` (and `GIT_INDEX_FILE`, `GIT_WORK_TREE` …) to the processes a hook
starts. In a main checkout `GIT_DIR` is the relative `.git`, so a test that runs `git init` /
`git commit` in a temporary directory still finds that directory's own `.git`. In a linked
worktree `GIT_DIR` is absolute: every git command of every test acts on the repository being
pushed, whatever its working directory. A `git remote add origin` in a test fails only because
`origin` already exists — one step from pushing test commits to the real remote.

**Rule.** Whatever a hook runs that is not about *this* repository — above all the test suite —
runs without the repository-locating variables: drop the names `git rev-parse --local-env-vars`
prints (`harness/prepush/run.py::test_env`). Test suites that create repositories scrub the same
names at start-up as a second layer (`tests/conftest.py`). Never "fix" a red pre-push by retrying:
check the repository's config and refs first.

**Guard.** `tests/test_leakguard.py::test_prepush_from_a_linked_worktree_keeps_tests_out_of_the_real_repository`
(pushes from a linked worktree through the real hook; red without `test_env`).
