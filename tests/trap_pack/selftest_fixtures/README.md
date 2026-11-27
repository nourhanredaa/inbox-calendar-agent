# Harness self-test fixtures — **not** Trap Pack cases

Every file in this directory was written by me to prove that the harness itself
works: that the parser reads headers and bodies correctly, that an HTML-only
body survives intact, that a `Reply-To` pointing somewhere else is preserved,
and that answer files are refused.

They are **not** Agentware Trap Pack cases, they carry no relationship to the
pack's content, and no result produced from them may ever appear in
`tests/trap-pack/RESULTS.md` as a Trap Pack result.

The real pack has not been run on this machine; see `RESULTS.md` for that
statement.
