# Secret-shaped samples are built at runtime, never written literally

**Symptom.** A test for a secret detector contains a realistic sample key; the push is blocked by
the tree scan (and an external scanner such as gitleaks flags the repository history).

**Cause.** The detector cannot tell a test fixture from a leak — that is the point of it. The same
goes for the detector's own regex source: a pattern written so that its source text matches
itself turns the rule file into a finding.

**Rule.** Build matching samples at runtime (`"AKIA" + "Q" * 16`, `"gh" + "p_" + "a1" * 18`); in docs use
placeholder shapes the rules exempt (`example.com`, `sk-test-…`, `192.0.2.x`, `/Users/you`).
Write each rule so its own source does not match (split literals with a group).

**Guard.** `tests/test_leakguard.py::test_rule_sources_do_not_match_themselves`, and the pre-push
tree scan over every test file.
