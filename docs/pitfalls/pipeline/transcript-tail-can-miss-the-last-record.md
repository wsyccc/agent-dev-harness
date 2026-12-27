# The tail of a transcript can miss its last record

**Symptom.** A session that is working is reported as having no transcript, or in the state it was
in one record ago; an unattended job ends in `blocked` with a reason that is not true.

**Cause.** Two shortcuts in reading the end of a JSON Lines file. (1) A fixed-size tail: one record
(a huge tool result) can be bigger than the tail, so no complete record is left in it. (2)
`str.splitlines()`: JSON strings may contain U+2028, U+2029 or U+0085 unescaped, and `splitlines`
breaks on those too, so the record falls into pieces that do not parse and is skipped.

**Rule.** Read records with `harness.dispatch.session.read_tail_with`, which reads a larger tail when
the first one holds no record of the wanted kind. Split JSON Lines on `\n` only, on bytes.

**Guard.** `tests/test_dispatch_watchdog.py::test_a_last_record_bigger_than_the_tail_is_still_read`
and `test_records_are_split_on_newlines_only`.
