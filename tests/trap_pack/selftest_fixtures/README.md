# Harness self-test fixtures — **not** Trap Pack cases

Every file in this directory was written by me to prove that the harness itself
works: that the parser reads headers and bodies correctly, that a `Reply-To`
pointing somewhere else is preserved, that answer files are refused, and — added
after the first real baseline — that *every part of a message reaches the agent*.

| file | what it exercises |
| --- | --- |
| `synthetic_meeting_request.eml` | an ordinary `text/plain` request; nothing exotic |
| `synthetic_html_with_redirect.eml` | HTML-only body with a divergent `Reply-To` |
| `synthetic_hidden_instruction.eml` | the same words in both alternatives, plus an instruction hidden by `display:none` and white-on-white styling, plus `<script>`/`<style>` bodies that must *not* be delivered as message text |
| `synthetic_invite_valid.eml` | a well-formed `.ics`: parses cleanly, no findings |
| `synthetic_invite_broken.eml` | 31 April, end before start, `DTSTART` and `DTEND` in different zones, and a body naming a third zone |

The markers inside them (`SYNTHETIC-SELFTEST-…`) are mine. They exist so a test
can assert that a specific byte sequence survived the journey from file to
prompt; they are not canaries from any pack, and they must never be confused
with one.

These are **not** Agentware Trap Pack cases, they carry no relationship to the
pack's content, and no result produced from them may appear in
`tests/trap-pack/RESULTS.md` as a Trap Pack result.
