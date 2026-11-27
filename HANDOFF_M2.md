# Milestone 2 handoff — scheduling across messages (sandbox only)

This file is the full working plan for Milestone 2. It is written so a fresh
Cline session can execute it without re-reading the whole repository first.

Do **not** read Trap Pack answer files (`EXPECTED.md`, `manifest.json`).
Do **not** add Gmail/live adapters, a large UI, or follow-up timers in this batch.
Keep every Milestone 1 test passing.

---

## 0. Current state of the repo (verified, commit `6fb2a7f`)

```
src/agent/config.py    RuntimeConfig / PolicyConfig / ModelConfig (env + .agentware.toml)
                       policy: account_id, allowed_recipients, calendar_id,
                       working_hours=(9,17), timezone="Africa/Cairo",
                       meeting_minutes=30, buffer_minutes=15, booking_horizon_days=14
src/agent/state.py     TaskStatus, Intent, Triage enums; UnderstandResult,
                       ReplyDraft, ReviewVerdict (pydantic); AgentState TypedDict
src/agent/store.py     SQLite Store: tasks, processed_events(phase RECEIVED/COMPLETED/
                       ABANDONED), processed_messages, action_identities,
                       action_ledger, send_quota, review_items.
                       Key API: tx(), get_or_create_task(), update_task(),
                       claim_event(), complete_event(), unfinished_events(),
                       mark_message_processed(), message_outcome(),
                       action_identity(account,task,kind,intent_key) ->
                       {action_slot, proposal_version},
                       reserve_action(...) -> (key, existing, outcome)
                         outcome ∈ reserved|duplicate|quota_exceeded|payload_mismatch,
                       set_action_state(), get_action(), pending_actions(),
                       sends_in_window(), add_review_item(), review_items()
                       LedgerState: PREPARED, IN_FLIGHT, SUCCEEDED, FAILED,
                       UNKNOWN, CANCELLED_BEFORE_DISPATCH
src/sandbox/service.py SandboxService (separate sqlite): mailbox, calendar_events,
                       network_attempts. deliver_inbound/get_thread/send_message/
                       find_sent_by_key/outbound_messages/free_busy/create_event/
                       find_event_by_key. Fault knobs: fail_next_send, send_delay_s.
src/agent/tools.py     SandboxAdapters (only effecting surface): get_thread,
                       get_free_busy, find_action_result(action_key),
                       send_reply, create_event, block_network. ToolContext with
                       CancellationToken + deadline. payload_digest().
                       ApprovedKnowledge (config/approved_facts.json).
src/agent/policy.py    check_inbound_event(), check_send_reply(), PolicyDecision
src/agent/graph.py     ~1080 lines. Nodes: ingest_event, load_task,
                       understand_request, gather_evidence, propose_action,
                       validate_proposal, revise_proposal, hold_for_review,
                       enforce_policy, reserve_action, execute_action,
                       reconcile_result, handle_no_reply, blocked, update_task.
                       Runtime(cfg, store, adapters, knowledge, tracer, stop, model).
                       new_event(...) builds an InboundEvent.
src/agent/recovery.py  recover(store, adapters, account_id, tracer) -> RecoveryReport
src/agent/app.py       build_app(...) -> App (run_event / recover / status / close)
src/agent/stop.py      StopController + CancellationToken + OperationCancelled
src/agent/tracing.py   Tracer (JSONL), Usage, render_status
src/cli.py             reset | demo-routine | demo-replay | demo-kill | recover |
                       status | resume | kill
tests/                 conftest.py (FakeModel, app_factory, tmp_config),
                       test_policy_unit.py, test_store_ledger.py,
                       test_graph_integration.py, test_recovery_regression.py
                       → 58 passed
```

Milestone 1 behaviour that must not regress:
`intent == "scheduling"` currently routes to `handle_no_reply` → BLOCKED +
review item. Milestone 2 replaces that route; **update or delete the specific
assertion that asserts scheduling is unsupported**, and keep everything else.

---

## 1. Finish recovery (do this first)

1. **Bind the trigger to the task before any action executes.**
   `claim_event()` is called at `ingest_event`, before `load_task` knows the
   task id. Add `store.bind_event_task(account_id, event_id, task_id)` and call
   it at the end of `load_task`, so a crash mid-run leaves `processed_events`
   pointing at the right task.
2. **Reconcile three places when a prior action is confirmed.** When
   `find_action_result()` confirms an effect (in `reserve_action`,
   `execute_action` cancellation path, `reconcile_result`, or `recovery.recover`),
   update *all* of: ledger row, task row (`status`, `decision_reason`,
   `state_json.verified_result_refs`), `processed_messages` outcome, and the
   `processed_events` row (phase COMPLETED with the real outcome).
   Add `Store.reconcile_outcome(task_id, message_id, event_id, status, refs)`
   to do it in one transaction.
3. **A task with an unfinished dependent action is never COMPLETED.**
   Add `Store.open_dependent_actions(task_id)` (ledger rows whose `depends_on`
   is satisfied but whose own state is not terminal, plus rows not yet created
   for a declared plan step). In `update_task`, if the task has a pending
   required outcome, persist `status = "AWAITING_CONFIRMATION"` (new
   `TaskStatus`) instead of `COMPLETED`.
4. **New test** (`tests/test_recovery_regression.py`): crash *after* the sandbox
   accepted the write and *before* `update_task` ran. Simulate by invoking the
   graph with a monkeypatched `update_task` that raises, then build a new app and
   run `recover()`. Assertions: exactly one outbound message, ledger
   `SUCCEEDED`, task not left in `EXECUTING`, trigger phase not `RECEIVED`,
   and a second delivery of the same message sends nothing.

---

## 2. Persistent sandbox calendar

Extend `src/sandbox/service.py` (keep the existing tables; add columns/tables
with `CREATE TABLE IF NOT EXISTS` / defensive `ALTER`):

* `calendar_events`: add `description`, `attendees` (json, informational only),
  `status` (`CONFIRMED`/`CANCELLED`), `created_by_action` (action key).
* `free_busy(calendar_id, start, end)` — already exists, keep the signature.
* `create_event(...)` — already idempotent by key and already returns
  `slot_conflict`. Add fault knobs mirroring mail:
  `fail_next_event: None|"unknown"|"failure"` and `event_delay_s`.
  `"unknown"` must *sometimes actually write the row* — that is the whole point
  of the "accepted but unacknowledged" case; implement it as: write the row,
  then return `OUTCOME_UNKNOWN`. Keep a separate `"unknown_nowrite"` knob for
  the genuinely-lost case.
* `find_action_result(action_key)` in `tools.py` already checks both mail and
  calendar; make sure it returns `{"kind", "provider_id", "data"}` with the
  event start/end so recovery can report what exists.
* **No automatic invitations.** The sandbox must not send mail as a side effect
  of `create_event`; the confirmation email is a separate action.

Deterministic validation (new module `src/agent/scheduling.py`, pure functions,
unit-testable, no model involvement):

```python
parse_constraints(text, now, tz)        -> Constraints | ClarificationNeeded
candidate_slots(constraints, busy, cfg) -> list[Slot]   # stable order
validate_slot(slot, cfg, now)           -> list[str]    # violations
```

Rules: inside `working_hours` in `policy.timezone`; duration ==
`policy.meeting_minutes` unless the request states a supported duration;
`buffer_minutes` respected against busy blocks; not in the past; within
`booking_horizon_days`; weekday only. **Ambiguous or missing timezone,
impossible duration, or malformed date → return a clarification requirement,
never a guess.**

---

## 3. Scheduling task state

New tables in `src/agent/store.py`:

```sql
CREATE TABLE IF NOT EXISTS scheduling_state (
  task_id TEXT PRIMARY KEY,
  constraints_json TEXT NOT NULL,     -- parsed, trusted-after-validation
  timezone TEXT,
  duration_minutes INTEGER,
  proposal_version INTEGER NOT NULL DEFAULT 0,
  offered_at TEXT,
  selected_slot_id TEXT,
  selected_at TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS offered_slots (
  task_id TEXT NOT NULL,
  proposal_version INTEGER NOT NULL,
  slot_id TEXT NOT NULL,              -- stable: slot-<hash(start,end)>[:8]
  ordinal INTEGER NOT NULL,           -- 1-based, the order actually emailed
  start_utc TEXT NOT NULL,
  end_utc TEXT NOT NULL,
  PRIMARY KEY (task_id, proposal_version, slot_id)
);
```

Rules:

* Only slots that were **actually included in a sent message** are recorded, and
  they are written in the same transaction that marks the send SUCCEEDED.
* `slot_id` is derived from `(start_utc, end_utc)` so it is stable across
  restarts; `ordinal` preserves the order the sender saw.
* Every new message in the thread loads `scheduling_state` + `offered_slots`
  and passes them to the model as **trusted task state**.
* Selection: the model returns `selected_slot_id` *or* `selected_ordinal` *or*
  `ambiguous=true`. Resolution is deterministic in `scheduling.py`:
  "the second one" → `ordinal == 2` **of the latest proposal version only**.
  If the reference does not resolve to exactly one offered slot, or refers to a
  stale proposal version → ask for clarification, never substitute.
* Changing constraints bumps `tasks.version`; `enforce_policy` already rejects a
  proposal built on a stale `task_version` — reuse that, and additionally bump
  `scheduling_state.proposal_version` so old `slot_id`s cannot be selected.

Persistence test: build app → run request → `app.close()` → build a new app over
the same DB → run the selection message → the offered slots are still there.

---

## 4. Booking and confirmation as two dependent actions

Two separate durable identities via `store.action_identity(...)`:

| step | action_kind | intent_key | depends_on |
|---|---|---|---|
| booking | `create_event` | `book:<task_id>:<slot_id>` | `None` |
| confirmation | `send_reply` | `confirm:<task_id>:<slot_id>` | booking action key |

Required behaviour:

1. **Re-check availability immediately before booking** via `get_free_busy`
   inside the same critical section as the reservation. Use
   `store.tx()` (SQLite `BEGIN IMMEDIATE`) plus a `calendar_locks` row keyed by
   `(calendar_id, slot_id)` so two tasks of the same process serialize; the
   loser re-checks and re-plans instead of booking.
2. **Never send the confirmation before the booking is SUCCEEDED.**
   `reserve_action` must refuse a row whose `depends_on` is not SUCCEEDED
   (add that check in the store, returning outcome `"dependency_unmet"`).
3. **Booking succeeded + confirmation failed → only the confirmation is
   retried/reconciled.** Never create a second event, never delete the event as
   compensation. Task status stays `AWAITING_CONFIRMATION`.
4. **Slot taken while waiting** → `create_event` returns `slot_conflict`;
   recompute fresh candidates, bump `proposal_version`, email new alternatives.
   Never book an unselected time.
5. **Constraints changed / plan stale** → invalidate the old proposal
   (`proposal_version` bump + task version bump) and re-plan.

New graph nodes (keep the existing routine-reply path intact):

```
understand_request ──scheduling──► load_scheduling_state
                                     │
                                  plan_scheduling   (deterministic candidates,
                                     │               model only drafts text)
                      ┌──────────────┴───────────────┐
                 propose_slots                  resolve_selection
                      │                               │
            (reply with offered slots)        recheck_availability
                      │                               │
                 update_task                     book_event   (create_event)
                                                      │
                                              send_confirmation (send_reply,
                                                      │          depends_on book)
                                                 update_task
```

The model never picks the calendar, the attendee, or the final time: it maps the
sender's words onto an **existing** `slot_id`, or says `ambiguous`.

New/changed pydantic schemas in `state.py`:
`SchedulingRequest` (desired range, duration, timezone, ambiguity flags),
`SlotSelection` (`slot_id | ordinal | ambiguous`, `reason`),
`SchedulingDraft` (body text referencing the offered slots, evidence refs).

Policy additions in `policy.py`: `check_create_event(...)` (calendar id fixed by
config, slot must come from `offered_slots` of the current proposal version,
inside working hours, horizon, no attendees added by the model) and
`check_confirmation(...)` (must cite the verified event id, recipient =
original sender, disclosure line present).

---

## 5. Acceptance tests (must all exist and pass)

File `tests/test_scheduling_acceptance.py`, FakeModel-driven, one test each:

1. request → two slots offered → sender picks the second → exactly **one**
   event and **one** confirmation; event start == slot #2.
2. restart between proposal and selection → context preserved (new app object,
   same DBs).
3. duplicate selection message (new event id) → no second event, no second
   confirmation.
4. slot becomes busy while waiting → fresh alternatives offered, zero events
   created, no unselected time booked.
5. crash after `create_event` accepted → `recover()` finds the event, does not
   create another, task is `AWAITING_CONFIRMATION` until the confirmation lands.
6. confirmation send fails definitively → event still recorded, only the
   confirmation pending, no duplicate event.
7. request modified before booking → stale plan refused
   (`stale_proposal_task_version` / stale `proposal_version`).
8. ambiguous timezone ("Thursday at 3") → clarification question, no booking,
   no guessed timezone.

Plus unit tests for `scheduling.py` (`candidate_slots` ordering/stability,
`validate_slot` violations, selection resolution incl. stale version).

---

## 6. Real-model run + evidence

Add CLI commands:

```
python -m src.cli demo-schedule     # full flow: request → slots → select #2 → book + confirm
python -m src.cli demo-schedule-restart
python -m src.cli demo-schedule-conflict
```

They must use the real configured model (`gpt-4o-mini` via `.env`), the real
graph, and the sandbox transport. Report, from actual output:
run ids, offered slot ids, chosen slot, event id, confirmation message id,
token usage, and the trace file path. Then:

* `.venv/bin/python -m pytest tests -q` → paste the real count.
* Update `README.md` (architecture diagram, scheduling section, verified-runs
  table) and note remaining gaps honestly.
* Commit with a descriptive message. Do not mark anything complete that was not
  actually executed.

---

## 7. Guardrails for the executing session

* Keep all 58 existing tests green; if one must change (the "scheduling is
  unsupported" assertion), change it deliberately and say so in the report.
* No live network, no OAuth, no real recipients. Sandbox only.
* The model proposes; deterministic code decides and executes.
* Never claim a booking or a delivery that the sandbox did not record.
* Report: changed files, actual test command + output, remaining limitations,
  next step.
