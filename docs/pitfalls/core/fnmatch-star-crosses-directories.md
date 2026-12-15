# fnmatch's `*` crosses directories

**Symptom.** In a "first matching rule wins" table, a rule like `lib/*.py` also claims
`lib/sub/x.py`, so a later, more specific rule for `lib/sub/**` never fires and files end up in
the wrong bucket without any error.

**Cause.** `fnmatch` treats `/` as an ordinary character: `*` matches across path segments.

**Rule.** Route paths with `harness.core.pathglob` (`*` and `?` stay inside one segment, `**` is
whole segments). Never use `fnmatch` for path tables.

**Guard.** `tests/test_infra.py::test_pathglob_star_stays_in_its_segment`.
