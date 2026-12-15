# Pitfalls — how to write a card

A pitfall card records one **generic** lesson that cost real time: something that looks right,
is wrong, and will be done again unless someone reads about it first.

- Location: `docs/pitfalls/<area>/<topic-as-a-sentence>.md`, where `<area>` is one of the areas in
  `devtools/lib/kb.py` (`core`, `pipeline`, `gates`, `push-gates`, `devtools`). One level only.
- Link it from the area's design doc (`docs/design/<area>.md`, section "Pitfalls"); the lint fails
  otherwise. Reading the design doc is mandatory before changing that area's code, so the link is
  what makes the card get read.
- Content, in this order: **Symptom** (what you see), **Cause**, **Rule** (what to do instead),
  **Guard** (the test that goes red if it comes back — every card has one).
- Public repo: write the lesson, not the story. No names of people, companies, hosts, tickets or
  internal tools; no dates of private incidents. If the lesson cannot be told without them, it
  does not belong here.
