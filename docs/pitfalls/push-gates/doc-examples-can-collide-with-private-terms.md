# Doc examples can collide with private terms

**Symptom.** A harmless-looking example in a public docstring (a first name used to illustrate a
case-sensitive denylist entry) is blocked by the commit hook.

**Cause.** Short names that are also everyday words are exactly what private denylists contain.
An author picking "a random name" for an example has a real chance of picking a colleague's.

**Rule.** Examples in public text use obviously fictional or generic words (`acme`, `Swift`,
`my-bot`, `example.com`). Do not "fix" a hit by rephrasing around the gate; change the example.

**Guard.** The leak gate itself on every commit
(`tests/test_leakguard.py::test_real_git_commit_runs_both_hooks` proves the hooks run on commit).
