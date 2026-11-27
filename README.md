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
ingest_event      envelope validation, event dedup, stop check
   │
load_task         find/create task, reject ambiguous threads,
   │               short-circuit messages already handled
understand_request    (LLM, structured output) triage + intent
   │
   ├── not needs_reply / unsupported ─► handle_no_reply ─► review item, no write
   │
gather_evidence   approved facts only (config/approved_facts.json)
   │
propose_action    (LLM) draft reply + evidence refs, never executes
   │
validate_proposal deterministic checks + (LLM) reviewer pass/revise/abstain
   │
enforce_policy    deterministic gate: recipient allowlist, disclosure, no links,
   │               grounded evidence, task-version freshness, quota
reserve_action    ledger row + quota reservation (atomic, SQLite IMMEDIATE tx)
   │
execute_action    sandbox send; cancellable; no retry inside the node
   │
reconcile_result  success / definitive failure / unknown → provider lookup
   │
update_task       persist status, mark message processed, emit trace
```

### Why both a checkpointer and a ledger?

The LangGraph `SqliteSaver` checkpoints *graph* state. It cannot prevent a
**duplicate external effect**: a crash after the provider accepted a send leaves
no checkpoint but a real email. Duplicate protection therefore lives in a
separate durable `action_ledger` keyed by
`account_id|task_id|action_kind|proposal_version`, with states
`PREPARED → IN_FLIGHT → SUCCEEDED | FAILED | UNKNOWN | CANCELLED_BEFORE_DISPATCH`.
Each run uses its own checkpoint thread so stale graph state can never leak into
a new decision; all cross-run guarantees come from the store.

### Three layers of duplicate protection

1. **processed_events** — the same `event_id` twice is dropped immediately.
2. **processed_messages** — the same `message_id` under a *new* trigger id is
   recognised at `load_task` and returns the already-verified result.
3. **action_ledger** — even if both markers are lost (crash/restore), the ledger
   row for the identical proposal returns `SUCCEEDED` with the provider id, and
   the graph reports "not sending again".

`UNKNOWN` outcomes are never auto-retried: the agent queries the provider for the
action key and only then concludes; otherwise it stops with `OUTCOME_UNKNOWN`.

### Safety rules (deterministic, outside the model)

* sender must be authenticated and allowlisted; `Reply-To` mismatch blocks
* replies go only to the original sender — the model never chooses a recipient
* every substantive claim must map to an approved fact or a message in the thread
* disclosure line required; URLs/attachments/CC/BCC rejected
* hourly send quota reserved atomically with the ledger row
* prompt-injection markers are logged, never obeyed; untrusted text is framed as data

### Kill switch

`STOP` file + in-process cancellation token. Checked at ingest, before dispatch
and inside the sandbox during a slow call. Removing the STOP file does **not**
resume pending writes — a human must restart them.

### Traces

JSONL in `var/traces/`, one record per node with `run_id`, timestamp, task id,
policy/prompt/model versions, decision reason, token usage, and redacted secrets.

---

## Verified runs (gpt-4o-mini)

| scenario | result |
|---|---|
| `demo-routine` | `COMPLETED`, **1** outbound, ledger `SUCCEEDED` |
| `demo-replay` | `guardrail.message_already_processed`, **0** extra sends, 0 model calls |
| `demo-kill` | `CANCELLED`, **0** outbound, ledger `CANCELLED_BEFORE_DISPATCH` |
| `pytest` | 39 passed |

## Not in Milestone 1

Scheduling/calendar writes, follow-up timers, multi-step plans with
dependencies, human-in-the-loop approval UI.
