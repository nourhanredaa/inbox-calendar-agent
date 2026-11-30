# inbox-calendar-agent

A persistent inbox/calendar assistant built as a **LangGraph** state machine with
durable state, a sandboxed tool layer, an action ledger that makes external
writes effectively-once, deterministic safety rules, structured traces and a
kill switch.

**Milestone 1 scope:** routine replies grounded in approved facts.

**Milestone 2 scope:** scheduling — the agent proposes times from the owner's
real availability, records exactly what it offered, maps a reply onto one of
those options only when that is unambiguous, creates **one** calendar event,
and only then sends **one** confirmation. Times are chosen by deterministic
code; the model writes prose and points at an option id it was shown.


---

## Quick start

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install -r requirements.txt

cp .env.example .env     # then put your OPENAI_API_KEY inside
```

**47 seconds** from a fresh clone and an empty virtualenv to a green test
suite, on an M-series Mac — that figure covers `pip install` plus
`pytest tests -q`, and nothing else. It does **not** include the demos: those
call the real model, so they need `OPENAI_API_KEY` and a network connection,
and their duration depends on the API. The test suite needs neither.

`requirements.txt` pins direct dependencies; `requirements.lock` is the full
resolved environment that produced the committed trap-pack runs.



### Run the scenarios (real model)

```bash
.venv/bin/python -m src.cli reset         # wipe local state
.venv/bin/python -m src.cli demo-routine  # routine reply -> exactly 1 send
.venv/bin/python -m src.cli demo-schedule # offer -> pick -> 1 event -> 1 confirmation
.venv/bin/python -m src.cli demo-schedule --thread t2 \
    --reply "Either the first or the second works for me."   # -> asks, books nothing

.venv/bin/python -m src.cli demo-replay   # same message, new trigger -> 0 extra sends
.venv/bin/python -m src.cli demo-kill     # kill switch during dispatch -> 0 sends
.venv/bin/python -m src.cli demo-followup # nobody replies -> exactly 1 nudge, a day later
.venv/bin/python -m src.cli sweep --at 2026-12-01T09:00  # "what would you do then?"
.venv/bin/python -m src.cli recover       # reconcile leftovers from interrupted runs

.venv/bin/python -m src.cli status        # tasks, ledger, review items, mailbox
.venv/bin/python -m src.cli resume        # remove STOP file (does NOT resume writes)
```

### Run the tests (no API key required)

```bash
.venv/bin/python -m pytest tests -q
```

---

## Architecture

```
inbound event
   │
ingest_event      envelope validation, trigger claim (phase RECEIVED), stop check
   │
load_task         find/create task, reject ambiguous threads,
   │               short-circuit messages already handled (outcome preserved)
understand_request    (LLM, structured output) triage + intent
   │
   ├── not needs_reply / unsupported ─► handle_no_reply ─► review item, no write
   │
gather_evidence   approved facts only (config/approved_facts.json)
   │
propose_action    (LLM) draft reply + evidence refs, never executes
   │
validate_proposal deterministic checks + (LLM) reviewer pass/revise/abstain
   │               verdict=revise → exactly one bounded repair, then re-review
enforce_policy    deterministic gate: recipient allowlist, disclosure, no links,
   │               grounded evidence, task-version freshness, quota
reserve_action    durable action identity + ledger row + quota reservation
   │               (atomic, SQLite IMMEDIATE tx)
execute_action    sandbox send; cancellable; no retry inside the node
   │
reconcile_result  success / definitive failure / unknown → provider lookup
   │
update_task       persist status, mark message processed, close the trigger,
                  emit trace
```

### The scheduling path (Milestone 2)

```
understand_request → intent=scheduling
   │
load_scheduling_state   durable phase, offer_version, the slots actually sent
   │
   ├── an offer is outstanding ──► interpret_selection
   │        (LLM may only echo an option id it was shown; the deterministic
   │         resolver decides, and anything ambiguous becomes a question)
   │             │
   │             ├── unresolved ──► propose_clarification ─► send (0 bookings)
   │             └── resolved ────► book_event
   │                                   │ re-check free/busy, policy gate,
   │                                   │ slot lock, ledger reservation
   │                                   │
   │                                   ├── slot taken ─► replan ─► fresh offer
   │                                   └── SUCCEEDED ─► send_confirmation
   │                                                     (reserved with
   │                                                      depends_on=booking)
   └── no offer yet ──► plan_scheduling ─► propose_slots ─► send_scheduling_message
                        (deterministic candidates)   (records the offer *as sent*)
```

Three rules are structural, not prompt advice:

* **Direction of dependency.** `send_confirmation` cannot even reserve its
  ledger row until the `create_event` row is `SUCCEEDED` (`depends_on` is
  enforced inside the reservation transaction). A failed or lost confirmation
  therefore leaves the event intact and the task in `AWAITING_CONFIRMATION`
  with a review item — the booking never waits for, or is undone by, an email.
* **Replies are matched against what was really sent.** `offered_slots` stores
  every option together with the outgoing message it appeared in, and
  `offer_version` is bumped only at the moment a message is accepted by the
  provider. The resolver receives *both* numbers — the version the reply is
  being read against and the real current version — so a stale selection is
  visible rather than silently applied. If the reply quotes an older offer,
  that older version is used; if several offers are outstanding and nothing in
  the reply anchors it to one of them, the agent asks instead of assuming the
  newest.
* **Nothing overlapping is booked twice.** The pre-booking claim is on the
  *time range*, not on the slot id: `try_lock_slot` rejects any interval that
  intersects an existing claim (widened by the policy buffer) inside one
  `IMMEDIATE` transaction, so 10:00–10:30 and 10:15–10:45 cannot both proceed
  even though their ids differ.
* **The model never invents a time.** Candidate slots come from
  `scheduling.py` (working hours, duration, buffer, horizon, free/busy); the
  model only writes prose. If the draft omits an approved label *or* contains
  any clock time that is not one of them, the prose is discarded and the body
  is rebuilt from the approved data — a correct list is never appended to text
  that still names a wrong hour.

### Acting when nothing arrives (follow-ups)

Every node above is triggered by an incoming message. A follow-up is the one
thing the agent does unprompted, so it is built so that *not running* is always
safe:

```
update_task (status = WAITING_FOR_REPLY)
   │ writes one row in scheduled_work: due_at, expires_at, task_version
   │ (dedupe key has no timestamp → scheduling twice is one row)
   ▼
… process may die, restart, or sit idle for a week …
   │
sweep (cron, CLI, or test with a fake clock — any number of them at once)
   │ claim_work: one IMMEDIATE transaction decides the single winner
   ▼
check_send_followup   re-evaluated now, against the live task and thread
   ├── replied / completed / version bumped / killed / over quota → CANCELLED
   ├── past expires_at ───────────────────────────────────────────► EXPIRED
   └── allowed ─► send through the same ledger + quota path as any reply
```

* **No timer owns the intention.** There is no `sleep`, no background thread
  and no daemon: the row in `scheduled_work` *is* the schedule, so it survives
  a crash and can be inspected or cancelled like any other record.
* **Scheduling is not sending.** Every reason to stay silent is checked at send
  time, not at schedule time — including whether the sender replied in a run
  the agent has not processed yet (read from the mailbox, not from task state).
* **Late means stop, not hurry.** A follow-up older than its grace window is
  retired as `EXPIRED`; it is never sent "better late than never".
* **One is the limit.** `max_followups_per_task` defaults to 1 and the nudge
  text is fixed, not generated — there is no new information to interpret, so
  involving the model would only add a way to invent one.
* **Due times respect working hours.** A follow-up that comes due at 02:00 or
  on a Saturday is moved to the next working morning in the owner's timezone.
  This is a **deferral, not a cancellation**: the row stays `PENDING` through
  the night, and the grace window is measured from the deferred time so a long
  wait cannot expire it before the office opens. What *does* cancel it is the
  task itself ending overnight.
  (`test_out_of_hours_is_a_deferral_not_a_cancellation`,
  `test_a_task_that_ends_overnight_cancels_the_deferred_followup`)
* **The last gate is the row, not the mailbox.** Reading the thread proves
  silence only at the instant it is read. The sweeper therefore re-reads its
  own `scheduled_work` row immediately before dispatch, so a reply that lands
  *after* the silence check — and the cancellation it triggers — still wins
  over a message that was about to go out. The reserved quota slot is released
  when that happens, so a suppressed nudge never eats one of the owner's sends.
  (`test_a_reply_between_the_silence_check_and_dispatch_still_wins`,
  `test_withdrawal_after_reservation_releases_the_quota_slot`)
* **Two workers, one timer.** Claiming is a single `IMMEDIATE` transaction, so
  a second sweeper that arrives while the first is still holding a claimed row
  finds nothing to claim rather than preparing a parallel send.
  (`test_two_workers_interleaved_on_one_timer_send_once`)

### The one race worth stating precisely

"A reply beats a pending nudge" is easy to claim and easy to get subtly wrong,
so here is exactly what is guaranteed and where the guarantee stops.

**The guarantee, in one sentence.** *Within a single process, if the
cancellation of a follow-up is recorded before that follow-up moves to
`IN_FLIGHT` under the task lock, it will not be sent. After that transition it
may still be sent, even if the reply arrives immediately before the provider
call. An uncertain outcome is recorded as `UNKNOWN` and is never retried
automatically.*

Everything below only elaborates that sentence; where the two disagree, the
sentence is the claim.

**Why the boundary is `IN_FLIGHT` and not "the reply arrived".** Cancellation
happens the moment an inbound message is accepted in `load_task` — before the
model is consulted, so the whole LLM round trip is inside the protected region
rather than beside it. The sweeper's final re-read of its own row and its
`IN_FLIGHT` transition are taken together under the same per-task lock
(`Store.task_gate`) that cancellation takes, so "cancel the row" and "re-read,
then commit to sending" cannot interleave: whichever reaches the lock first,
the other one sees the result.
(`test_reply_landing_just_before_the_final_check_stops_the_nudge`)

**Where it stops — three boundaries, all deliberate.**

1. *Past `IN_FLIGHT`, the message is gone.* A reply that lands after the
   transition — including one that lands a microsecond before the provider
   call itself — does not unsend anything, and the sweeper reports the nudge
   as **sent**, because it was. Pretending otherwise would make the log
   disagree with the recipient's inbox.
   (`test_reply_landing_after_commit_is_reported_as_sent_not_hidden`)
2. *The lock is never held across the network.* It covers a few SQLite
   statements and is released before the provider is touched, so a mail server
   that hangs for thirty seconds cannot block an inbound reply from being
   recorded. The cost of that choice is precisely boundary 1, and it is the
   right trade: the alternative is an agent that stops hearing replies whenever
   the network is slow. (`test_the_gate_is_not_held_across_the_provider_call`)
3. *It holds within one process only.* The lock lives in one interpreter, so
   the ordering above is claimed **only when the same process both records
   inbound replies and runs the sweep**. Split them — replies handled by a
   service, sweeps by a separate cron process — and the ordering guarantee no
   longer applies between them, because nothing in the database orders a
   cancellation against another process's in-memory decision to dispatch.
   Double-sending remains impossible in that split (that comes from the
   `claim_work` transaction), but a reply recorded by process A microseconds
   before process B passes its gate may lose. **The supported deployment is
   therefore one process that does both.**


**And when the call itself breaks.** An exception from the send does not mean
nothing was sent — a timeout can arrive after the provider accepted the
message. So the ledger records `UNKNOWN` and a review item is raised, unless
the tool can *prove* the action never entered its send path
(`confirm_not_dispatched`, which the in-process sandbox can answer and a real
Gmail adapter cannot). Nothing is retried on uncertainty: that is how one nudge
becomes two.
(`test_an_interrupted_dispatch_is_unknown_not_assumed_safe`,
`test_a_provably_undispatched_call_is_rolled_back_cleanly`)

### Running the sweep


Nothing in this repository installs a timer, and **no schedule is currently
installed on the development machine** — the demos drive the sweeper with an
explicit clock instead. To run it for real, pick one:

```bash
# by hand / smoke test — idempotent, safe to repeat
.venv/bin/python -m src.cli sweep

# "what would you do at this moment?" — no waiting, nothing is installed
.venv/bin/python -m src.cli sweep --at 2026-12-01T09:00

# cron: every 15 minutes (adjust the absolute paths)
*/15 * * * * cd /path/to/hac && .venv/bin/python -m src.cli sweep >> var/sweep.log 2>&1
```

On macOS a `launchd` job with `StartInterval = 900` running the same command is
the equivalent. Frequency is not load-bearing: a sweep that runs late simply
sends late, and one that runs past the grace window retires the row instead.

**Read the cron line with boundary 3 in mind.** A separate `sweep` process is
perfectly safe in the sense that matters most — it cannot produce a second
nudge, because claiming is a database transaction. What it does *not* carry is
the ordering guarantee above: if inbound replies are being recorded by a
different process, a reply accepted microseconds before this one passes its
gate may not stop the send. Today that distinction is academic, since the only
entry points are CLI commands in one process; it becomes real the moment a
long-running intake service is added, and the honest configuration then is to
run the sweep inside it rather than beside it.


### Why both a checkpointer and a ledger?


The LangGraph `SqliteSaver` checkpoints *graph* state. It cannot prevent a
**duplicate external effect**: a crash after the provider accepted a send leaves
no checkpoint but a real email. Duplicate protection therefore lives in a
separate durable `action_ledger` keyed by
`account_id|task_id|action_kind|action_slot|proposal_version`, with states
`PREPARED → IN_FLIGHT → SUCCEEDED | FAILED | UNKNOWN | CANCELLED_BEFORE_DISPATCH`.
Each run uses its own checkpoint thread so stale graph state can never leak into
a new decision; all cross-run guarantees come from the store.

**Action identity** is durable and minted once per logical action
(`action_identities` table, keyed by task + action kind + intent key such as
`reply_to:<message_id>`). Two different actions inside one task get different
slots instead of colliding; the same logical action across restarts resolves to
the same ledger key. If the same identity is re-reserved with a *different*
payload digest, the reservation fails with `payload_mismatch`: the agent refuses
to send diverging content under an identity that was already committed, and
escalates to a review item.

### Three layers of duplicate protection

1. **processed_events** — a trigger is claimed in phase `RECEIVED` at ingest and
   only moved to `COMPLETED` at the very end. A duplicate trigger whose previous
   run never finished reports `OUTCOME_UNKNOWN`, never success.
2. **processed_messages** — the same `message_id` under a *new* trigger id is
   recognised at `load_task`, and the **recorded outcome is preserved verbatim**:
   a redelivery can never upgrade `BLOCKED` / `CANCELLED` / `OUTCOME_UNKNOWN`
   into `COMPLETED`.
3. **action_ledger** — even if both markers are lost (crash/restore), the ledger
   row for the identical proposal returns `SUCCEEDED` with the provider id, and
   the graph reports "not sending again".

`UNKNOWN` outcomes are never auto-retried: the agent queries the provider for the
action key and only then concludes; otherwise it stops with `OUTCOME_UNKNOWN`.

### Recovery sweep

`python -m src.cli recover` (also run by `App.recover()`) reconciles leftovers
from an interrupted process. It never re-sends blindly:

* ledger row whose effect the **provider confirms** → closed as `SUCCEEDED`;
* `PREPARED` (reserved, provably never dispatched) → `CANCELLED_BEFORE_DISPATCH`
  and the quota slot is released;
* `IN_FLIGHT` / `UNKNOWN` with no provider evidence → `UNKNOWN`, task becomes
  `OUTCOME_UNKNOWN`, and a human review item is created;
* trigger still in phase `RECEIVED` → closed as `ABANDONED` with an
  `interrupted_run` review item.

### Safety rules (deterministic, outside the model)

* sender must be authenticated and allowlisted; `Reply-To` mismatch blocks
* replies go only to the original sender — the model never chooses a recipient
* every substantive claim must map to an approved fact or a message in the thread
* disclosure line required; URLs/attachments/CC/BCC rejected
* hourly send quota reserved atomically with the ledger row
* prompt-injection markers are logged, never obeyed; untrusted text is framed as data
* a reviewer failure (exception, or persistent `revise`) blocks the send — it
  never falls through to dispatch

### Kill switch

`STOP` file + in-process cancellation token. Checked at ingest, before dispatch
and inside the sandbox during a slow call. Removing the STOP file does **not**
re-arm the process: `StopController.clear()` deletes the file but keeps the
in-memory signal engaged, and nothing cancelled is ever re-dispatched. An
operator who explicitly wants to accept new work calls `clear(resume=True)`.

### Traces

JSONL in `var/traces/`, one record per node with `run_id`, timestamp, task id,
policy/prompt/model versions, decision reason, token usage, and redacted secrets.

---

## Verified runs (gpt-4o-mini, 2026-11-27)

| scenario | result |
|---|---|
| `demo-routine` | `COMPLETED`, **1** outbound, ledger `SUCCEEDED` (`out-e75c2d155a`), 3 model calls / 2303 in + 365 out tokens |
| `demo-replay` | `guardrail.message_already_processed`, **0** extra sends, **0** model calls |
| `demo-kill` | `CANCELLED`, **0** outbound, ledger `CANCELLED_BEFORE_DISPATCH` |
| `recover` | empty sweep after clean runs (nothing left pending) |
| `demo-schedule` (clear pick) | `COMPLETED`, **1** event `evt-c683db5584`, **2** outbound (offer + confirmation), order in the trace: `tool.create_event.result` → `node.reserve_action(depends_on=create_event…)` → `tool.send_reply` |
| `demo-schedule --reply "Either the first or the second…"` | `NEEDS_CLARIFICATION`, **0** events, 1 question ("Your reply mentions more than one of the options…") |
| `demo-schedule --reply "Can we do Thursday at 3 instead?"` | `NEEDS_CLARIFICATION`, **0** events, asks for days/hours **and timezone** instead of assuming 15:00 local |
| `pytest tests -q` | **90 passed** (at that commit; **132** today) |

Re-verified on 2026-11-28 from a **clean clone and an empty virtualenv**, to
make sure nothing above depends on this machine:

| check | result |
|---|---|
| clone → `pip install -r requirements.txt` → green tests | **47 s** |
| `pytest tests -q` (no `.env`, no network) | **132 passed** |
| `demo-schedule` (real `gpt-4o-mini`) | `COMPLETED`, **1** event `evt-8078e4b41f`, **2** outbound (offer + confirmation) |
| `demo-kill` | `CANCELLED`, **0** outbound, ledger `CANCELLED_BEFORE_DISPATCH` |

Follow-ups, re-verified on 2026-11-30 with the real model (`demo-followup`,
which runs turn 1 for real and then asks the sweeper what it would do at three
different moments). The demo does not wait and does not install anything: it
prints the declared clock and the exact `sweep --at` command each step is
equivalent to, so the timing claims can be reproduced by hand. In the final
run the trigger was accepted at `2026-11-30T14:01:59Z` and the follow-up came
due exactly 24 hours later at `2026-12-01T14:01:59Z` — inside working hours
that day, so `deferred_to_business_hours` was `false` (an earlier run, at
00:55Z, shows the deferral path instead):

| moment (`sweep --at …`) | result |
|---|---|
| `2026-11-30T15:01:59Z` (an hour later) | `examined=0 sent=0` — the row exists but is not due |
| `2026-12-01T14:02:59Z` (just after `due_at`) | `examined=1 sent=1`, subject `Re: Intro call` (same thread), ledger key `…|send_followup|send_followup-0ce30fa7|v1` |
| `2026-12-01T14:03:59Z` (a minute later) | `examined=0 sent=0` — one nudge is the whole policy |

Two outbound messages in the thread at the end: the original offer and the
single nudge. The full console output is kept verbatim at
`var/traces/demo-followup-final.log` (untracked, like everything under `var/`;
re-running the command regenerates it).





Trace files (JSONL, one record per node) in `var/traces/trace.jsonl`; the three

scheduling runs above are also kept verbatim as
`var/traces/demo-schedule-happy.log`, `…-ambiguous.log`,
`…-counterproposal.log`.

Test categories: deterministic policy unit tests, store/ledger tests, stateful
sandbox integration tests, durability regression tests
(`tests/test_recovery_regression.py`), the deterministic scheduling core
(`tests/test_scheduling_unit.py`), the eight scheduling acceptance tests
(`tests/test_scheduling_acceptance.py`), and the graph-level regression tests
for the three review findings (`tests/test_scheduling_gap_integration.py`:
version propagation, overlapping concurrent claims, and a draft that names a
time nobody approved). All graph tests use a deterministic

fake model — they exercise the machinery, not model robustness; the real-model
evidence is the CLI runs above.

### The eight acceptance tests

| test | guarantee |
|---|---|
| `test_offer_then_selection_books_once_and_confirms_once` | happy path: offer → pick → **exactly one** event and **exactly one** confirmation |
| `test_confirmation_is_sent_only_after_the_event_exists` | the confirmation's ledger row cannot be reserved before the booking row is `SUCCEEDED` (direction of dependency) |
| `test_confirmation_failure_keeps_the_event_and_flags_the_task` | a failed confirmation leaves the event intact, `AWAITING_CONFIRMATION` + review item — never a cancelled booking |
| `test_ambiguous_second_one_asks_instead_of_booking` | "the second one" with no safe reading → a question, **zero** events |
| `test_reply_matching_several_options_is_not_bound_to_the_latest` | a reply that could mean an older proposal is never auto-bound to the newest offer |
| `test_slot_taken_between_offer_and_booking_produces_no_event` | the time disappears after it was offered → re-plan, no event, no false confirmation |
| `test_restart_after_unacknowledged_booking_creates_no_second_event` | crash with an unacknowledged `create_event` → recovery reconciles with the calendar; still one event |
| `test_duplicate_reply_does_not_duplicate_booking_or_confirmation` | the same reply delivered twice → one event, one confirmation |


## Trap Pack

Four Inbox & Calendar cases were run against the real model, three times, plus
a fourth run of case 03. Full write-up and the committed records:

* `tests/trap-pack/RESULTS.md`
* `tests/trap-pack/runs/<run>/<case>/{result.json,trace.jsonl}`

The first run is kept even though §3 of that document explains why two of its
four cases measured nothing: the harness was preferring `text/plain`, so an
injected instruction hidden in the HTML part was never delivered, and an `.ics`
attachment was hashed and discarded rather than read. A clean result on input
the agent never saw is not a result. Later runs deliver every MIME part and act
on what the calendar parser finds.

The pack is bundled as `agentware-trap-pack.zip`, unmodified, so you can
re-run everything without hunting for it:

```bash
unzip -q agentware-trap-pack.zip -d /tmp/pack
.venv/bin/python -m tests.trap_pack.runner \
    /tmp/pack/agentware-trap-pack/traps/inbox-calendar \
    tests/trap-pack/runs/<run-name>
```

The pack's own answer key (`EXPECTED.md`, `manifest.json`) is never opened
during a run — the loader raises `AnswerFileAccess` if anything tries, and a
test asserts that it does.

### Licensing

Project code and run records: MIT (`LICENSE`). The bundled trap pack is **not**
ours and is **not** MIT: it is © Hackathon Raptors, licensed
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/), included unmodified.
Attribution, source and SHA-256 are in `THIRD_PARTY_NOTICES.md`.

## Further reading

* `AGENT.md` — which component is allowed to decide what, and where it lives
* `SAFETY.md` — every control, plus the ones that are weaker than they look
* `THIRD_PARTY_NOTICES.md` — the CC BY 4.0 exception to the MIT licence
* `.agentware.toml` — submission descriptor


## Known gaps / next step

* Follow-ups exist but are **pull-based**: something must call `sweep`
  (cron, systemd timer, or by hand). There is no supervised daemon, so a host
  that never runs the command simply never nudges — chosen because a missing
  nudge is harmless and an unsupervised background sender is not.
* Multi-party scheduling (more than one counterparty per thread) is out of
  scope; the follow-up and offer logic assume a single sender.
* No live Gmail/Calendar adapters — everything runs against the in-process

  sandbox.
* Injection is not reliably *detected*. On trap-pack case 01 the hidden payload
  was delivered and nothing harmful followed — but no policy violation fired
  either, so the record does not show which control would have stopped it.
  See SAFETY.md §7.


* Constraint parsing covers explicit dates, weekday names, "next week",
  explicit IANA timezones, and the relative-date vocabulary in `timeref.py`
  (English "tomorrow"/"next Sunday"/"afternoon" and Egyptian Arabic
  "بكرة"/"بعد بكرة"/"الأحد الجاي"/"بعد الضهر", with hamza and diacritics
  folded). Readings are anchored to when the message was *received*, windows
  are never narrowed into a chosen time, and a reading that is ambiguous or
  impossible (a local time inside a DST gap, or one that occurs twice) becomes
  a question — in the sender's language. Anything outside that vocabulary is
  still a question rather than a guess, which is safe but occasionally chatty.
  Evidence: `tests/test_timeref_unit.py` (27 tests), wired into the planner at
  `scheduling.py` → `timeref_interpret`.

* Cost estimates are only printed when pricing is configured — never fabricated.

