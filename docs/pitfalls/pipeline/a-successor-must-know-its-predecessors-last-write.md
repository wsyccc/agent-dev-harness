# A successor must know its predecessor's last write

**Symptom.** A finished job is resumed (review comments, a person's answer) and nothing happens for two
minutes. Or: the message it was resumed with never arrives, and the session is only told to continue.

**Cause.** (1) "Is somebody else using this session?" is judged by how fresh its transcript is, minus the
writes of the watchdog's own turns. That exception lived in memory, so a new driver took the turn of the
previous one for a stranger's. (2) The message was dropped when the turn was *started*, not when it had run;
a turn that fails at once delivered nothing.

**Rule.** What a process excludes as "my own" has to be stored with the job, not in the process. Forget a
message only after seeing that it arrived.

**Guard.** `tests/test_dispatch_watchdog.py::test_a_resumed_job_knows_its_own_last_turn` and
`test_a_note_for_the_session_is_repeated_until_a_turn_really_ran`.
