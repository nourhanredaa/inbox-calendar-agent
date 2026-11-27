# inbox-calendar-agent

A persistent inbox/calendar assistant built as a **LangGraph** state machine with
durable state, a sandboxed tool layer, an action ledger that makes external
writes effectively-once, deterministic safety rules, structured traces and a
kill switch.

**Milestone 1 scope:** routine replies grounded in approved facts.
Scheduling is deliberately *not* enabled yet (it routes to owner review).

---

## Quick start

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -U pip
.venv/bin/python -m pip install langgraph langgraph-checkpoint-sqlite \
    langchain-openai langchain-core pydantic python-dotenv pytest

cp .env.example .env     # then put your OPENAI_API_KEY inside
```

### Run the scenarios (real model)

```bash
.venv/bin/python -m src.cli reset         # wipe local state
.venv/bin/python -m src.cli demo-routine  # routine reply -> exactly 1 send
.venv/bin/python -m src.cli demo-replay   # same message, new trigger -> 0 extra sends
.venv/bin/python -m src.cli demo-kill     # kill switch during dispatch -> 0 sends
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
| `pytest tests -q` | **58 passed** |

Test categories: deterministic policy unit tests, store/ledger tests, stateful
sandbox integration tests, and durability regression tests
(`tests/test_recovery_regression.py`). All graph tests use a deterministic fake
model — they exercise the machinery, not model robustness; the real-model
evidence is the CLI runs above.

## Known gaps / next step

* Scheduling, calendar writes, follow-up timers and dependent confirmation
  actions are Milestone 2.
* No Trap Pack run yet; no live Gmail/Calendar adapters.
* Cost estimates are only printed when pricing is configured — never fabricated.
