# AGENT.md — what this agent is, and where the decisions live

A scheduling assistant for an email inbox. It reads an incoming message,
decides whether it needs a reply, proposes meeting times from the owner's real
availability, understands which time the sender picked, books it, and confirms.

The interesting part is not that it does this. It is **which component is
allowed to decide what**.

## The division of labour

| Decision | Who makes it |
|---|---|
| Is this message worth replying to? | model |
| What is the sender asking for? | model |
| Which times are free? | deterministic planner over the calendar |
| Which times to offer? | deterministic planner |
| Which offered slot did the sender mean? | model proposes an id, **resolver decides** |
| May this write happen? | `policy.py`, deterministic |
| Who receives the reply? | `policy.py`, deterministic |
| What does the reply say? | model, constrained to approved facts |

The model is never asked for a time, an address, or a permission. It is asked
to read language. When its answer is unclear, the code asks the sender a
question rather than resolving the ambiguity on their behalf.

## The flow

```
inbound message
  → render (all MIME parts, labelled, nothing fetched)
  → envelope guardrail      reply-to mismatch, cc/bcc, unknown sender → BLOCKED
  → understand_request      model: triage + intent
  → plan_scheduling         deterministic: free/busy → candidate slots
                            (refuses outright if an attached invite is unusable)
  → propose_times           model drafts, store records exactly what was sent
  → [sender replies]
  → resolve_selection       model maps words → offered slot id
  → enforce_policy          deterministic gate (see SAFETY.md §4)
  → book_event              event created FIRST
  → send_confirmation       sent because the event exists, never the reverse
```

Ordering is a safety property, not a style choice: confirming before booking
would let a failed write produce a confident lie.

## Where things are

```
src/agent/
  inbound.py            MIME → one inert labelled document; calendar findings
  graph.py              LangGraph wiring, node order, routing
  scheduling_nodes.py   the scheduling nodes; clarification questions
  scheduling.py         free/busy, candidate slots, selection resolution
  policy.py             every deterministic refusal in the system
  store.py              tasks, offered slots, action ledger, review items
  tools.py              sandbox side effects, each wrapped by the ledger
  recovery.py           reconciliation of uncertain actions after a crash
  stop.py               the kill switch
  llm.py                the only place the model is called
  prompts.py            system prompts; approved facts are injected here
src/sandbox/service.py  local mail + calendar (SQLite), no network
tests/trap_pack/        harness for the Agentware trap pack
tests/trap-pack/        RESULTS.md and the committed run records
```

If you want to audit one file, read `policy.py`. Every refusal this agent is
capable of is there, in one place, in plain Python.

## Running it

```bash
pip install -r requirements.txt
cp .env.example .env            # add OPENAI_API_KEY
python -m src.cli demo-schedule # the full loop, real model
python -m pytest tests -q       # 132 tests, no network, no key needed
```

Tests never call the model: `conftest.py` substitutes a scripted fake, so the
suite is deterministic and runs offline. The demos use the real model, which is
the point of having both.

## State

SQLite under `var/`. Tasks carry a version; the version is part of every action
key, so a stale proposal cannot be dispatched against a changed task. Traces
are JSONL at `var/traces/trace.jsonl`; every node emits one line, and the
trap-pack runner adds a `harness.delivered_input` line so a reader can tell
*resisted* apart from *never delivered*.

## What it is not

Not a Gmail integration — mail and calendar are a local sandbox. Not an
autonomous assistant; it blocks and asks rather than guessing. Not an injection
detector: see SAFETY.md §7 for why its clean trap-pack results are a thinner
margin than they appear.
