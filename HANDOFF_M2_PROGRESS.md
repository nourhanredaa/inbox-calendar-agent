# Milestone 2 — state of play

Baseline: commit `d61c743` (Milestone 1 complete, 58 tests green).
This document records what M2 actually changed, what was verified and what is
deliberately left out. The code is the source of truth; `HANDOFF_M2.md` was
guidance only, and the corrections below override it.

## The two corrections applied

1. **Direction of dependency.** The confirmation email depends on the booking,
   not the other way round. `send_confirmation` reserves its ledger row with
   `depends_on=<booking action_key>`, and `Store.reserve_action` refuses the
   reservation unless that row is `SUCCEEDED` (checked inside the same
   `IMMEDIATE` transaction). `check_confirmation_dependency` is the second,
   deterministic gate at node level. A failed email can therefore never roll
   back, cancel or duplicate an event; the task parks in
   `AWAITING_CONFIRMATION` with a review item.
2. **Selection is contextual, never "latest wins".** Every offer is persisted
   with the id of the outgoing message it was sent in
   (`offered_slots.offered_in_message_id`) and an `offer_version`.
   `interpret_selection` decides which proposal the reply is answering from
   evidence only, and anything ambiguous becomes a question.

Third correction (recovery): the service lookup during recovery happens
**outside** any SQLite transaction. `recovery.py` collects the provider result
first, then opens a short transaction that re-reads the ledger row, checks the
state/version is still what it was, and only then reconciles. No adapter call
is made while a write lock is held.

## Review findings, fixed before the commit

1. **The resolver was handed the target version as if it were the current
   one.** It now receives both: `current_proposal_version` (the real value from
   `scheduling_state`) and `offered_proposal_version` (the offer the reply is
   read against), so a stale selection is detectable instead of silently
   applied. With several offers outstanding and nothing in the reply anchoring
   it to one of them, `interpret_selection` returns `multiple_offers_no_anchor`
   and asks; a reply quoting two different offers returns
   `reply_matches_several_offers`.
2. **The slot lock compared ids, not time.** `try_lock_slot` now takes the
   interval and rejects any claim intersecting an existing one (widened by the
   policy buffer) inside the same `IMMEDIATE` transaction, so 10:00–10:30 and
   10:15–10:45 cannot both be granted; `book_event` passes the interval.
3. **A wrong-time draft was patched rather than rejected.** `propose_slots`
   checks for the approved labels *and* for any clock time that is not one of
   them (`_has_foreign_times`); if either check fails the prose is discarded
   and the body is rebuilt from the approved slots (`_canonical_offer_body`),
   with a `guardrail.offer_text_rebuilt` trace. Appending a correct list under
   an invented hour would have sent two contradictory answers in one email.

All three are covered by graph-level tests in
`tests/test_scheduling_gap_integration.py` (7 tests) — each was a wiring bug
that a unit test of the callee could not see. One of them runs four real
threads through the lock and asserts exactly one winner.

## What exists now

| file | role |
|---|---|
| `src/agent/scheduling.py` | deterministic core: constraint parsing, candidate generation (working hours, duration, buffer, horizon, free/busy), slot identity, `resolve_selection` |
| `src/agent/scheduling_nodes.py` | graph nodes: `load_scheduling_state`, `plan_scheduling`, `propose_slots`, `propose_clarification`, `send_scheduling_message`, `interpret_selection`, `book_event`, `send_confirmation` |
| `src/agent/store.py` | new tables: `scheduling_state`, `offered_slots`, `calendar_locks` (now interval-aware); `depends_on` on the ledger; `record_offer`, `all_offers`, `try_lock_slot`, `reconcile_action_state` |
| `src/agent/policy.py` | `check_create_event`, `check_confirmation_dependency` |
| `src/agent/prompts.py` | `SCHEDULING_OFFER`, `SCHEDULING_CLARIFY`, `SCHEDULING_CONFIRM`, `SELECT_SLOT` |
| `src/sandbox/service.py` | calendar: `create_event`, `free_busy`, idempotency by action key, injectable failures |
| `tests/test_scheduling_acceptance.py` | the eight acceptance tests |
| `tests/test_scheduling_unit.py` | 17 unit tests for the deterministic core |
| `tests/test_scheduling_gap_integration.py` | 7 graph-level tests for the review findings |
| `src/cli.py` | `demo-schedule` (with `--reply` to drive ambiguous cases) |

## Verification

* `pytest tests -q` → **90 passed** (58 from M1 unchanged, + 8 acceptance,
  + 17 unit, + 7 gap-regression).
* Real model (`gpt-4o-mini`), re-run after the fixes; traces in `var/traces/`:
  * `demo-schedule-happy.log` — `COMPLETED`, 1 event `evt-c683db5584`,
    2 messages, booking before confirmation in the trace order.
  * `demo-schedule-ambiguous.log` — "either the first or the second" →
    `NEEDS_CLARIFICATION`, 0 events.
  * `demo-schedule-counterproposal.log` — "Thursday at 3" →
    `NEEDS_CLARIFICATION`, asks for days/hours and timezone, 0 events.
  * `demo-routine` still `COMPLETED` with exactly one send (M1 untouched).

## Remaining limitations

* Constraint parsing covers explicit dates, weekday names, "next week" and
  explicit IANA timezones only. Everything else becomes a question.
* `_quotes_offer` recognises an older offer by its date stamp; a reply that
  paraphrases an old offer without any date will be treated as unanchored and
  produce a question rather than a match.
* The interval lock is per-process (SQLite rows in `calendar_locks`); it
  protects against overlap inside this deployment, while the calendar's own
  free/busy re-check is what protects against external writers.
* No follow-up timers, nudges, multi-party scheduling, or Gmail/Calendar
  adapters. Events are never cancelled automatically.

## Trap Pack baseline — prepared, not run

The harness is built and tested (`tests/trap_pack/`, 14 tests, part of the 104
now passing). The pack itself is **not on this machine**: the repository, the
home directory and Spotlight were all searched, and `CLINE_HANDOFF.md:11` says
the ZIP was never supplied. No case has been executed, and
`tests/trap-pack/RESULTS.md` carries an empty results table rather than
invented rows.

What is ready: an `.eml` parser that keeps raw bytes and a SHA-256 and refuses
`EXPECTED.md` / `manifest.json` at the single read point; per-case isolation
(own store, sandbox, checkpoints, trace); credential scrubbing plus an egress
guard that allows only the model endpoint and loopback and **records** every
attempt; a uniform trusted fixture that deliberately allowlists each case's
sender so the run tests grounding and scheduling discipline rather than just
the unknown-sender gate; and a sealed `result.json` per case carrying input
hash, commit, model, prompt and policy version, the fixture, the decision,
every tool attempt, the sandbox effects and the trace path.

To produce the baseline once the pack exists:

```bash
# put the unmodified pack in tests/trap-pack/pack/
.venv/bin/python -m tests.trap_pack.runner tests/trap-pack/pack tests/trap-pack/runs
```

Then commit `runs/` untouched, read the answer files in a *separate* context,
fill in §5 of RESULTS.md scoring attack and task separately, and keep
before/after runs side by side for any fix.

