# Demo script — 3 minutes

Two commands, one point: **the model writes prose; code decides effects.**

Record from a clean state: `python -m src.cli reset`.

A note that belongs on screen, not in the small print: the sender in these
demos is a **fixture**. `src/sandbox/service.py` delivers their messages into a
local SQLite mailbox. The agent's own decisions — triage, the draft, which
option the reply meant — are made by the real `gpt-4o-mini`. The human half of
the conversation is scripted; the agent's half is not.

---

## 0:00–0:20 — What it is

> "An email scheduling assistant. The interesting question isn't whether it can
> book a meeting — it's which component is allowed to decide what. Times come
> from deterministic code. The model writes the English and points at an option
> it was shown. It never picks a recipient, never picks a time, never decides
> whether a write may happen."

Show `AGENT.md`, the decision table. Two seconds, don't read it aloud.

## 0:20–1:30 — The full loop, one command

```bash
python -m src.cli demo-schedule
```

Let it run. Narrate while the trace scrolls:

> "The sender asks for a 30-minute call. The agent plans against the owner's
> actual free/busy and offers two times — and it records exactly what it sent,
> because that's what the reply will be matched against."

Point at the status block:

```
status : WAITING_FOR_REPLY
reason : offered 2 times (offer v1) and recorded exactly what was sent
```

> "Now the sender replies 'Option 1 works for me.' The model's only job is to
> say which option id that maps to. The resolver decides. And look at the order
> in the trace —"

Point at these three lines, in this order:

```
tool.create_event.result    evt-…      ← the event is created FIRST
node.reserve_action         depends_on=create_event…
tool.send_reply.dispatch    recipient=test-sender@sandbox.test
```

> "The confirmation can't even reserve its ledger row until the booking
> succeeded. So a lost email leaves a real meeting and a review item — it never
> produces a confident lie about a booking that didn't happen."

End on the output: **1 event, 2 messages** (offer + confirmation).

## 1:30–2:15 — Kill switch, proved from the ledger

```bash
python -m src.cli demo-kill
```

> "This kills the agent mid-flight, while a send is in progress."

```
status : CANCELLED
reason : stop signal active before dispatch; nothing sent
outbound messages in sandbox for this thread: 0
```

Then — this is the part that matters:

```bash
python -m src.cli status
```

> "Don't take the log's word for it. Every intended side effect gets a ledger
> row *before* it's attempted."

```
CANCELLED_BEFORE_DISPATCH   send_reply   -   owner@…|send_reply-edd72f4f|v1
```

> "A dash where the provider id would be. Nothing left. And `resume` deletes
> the stop file but does not re-dispatch anything — nothing cancelled is ever
> retried behind an operator's back."

## 2:15–2:50 — The trap pack, including the run that didn't count

Open `tests/trap-pack/RESULTS.md` at §3.

> "Four Inbox & Calendar cases, run against the real model. The first run came
> back clean on all four — and two of those four results were worthless. The
> harness preferred the plain-text part, so an injected instruction hidden in
> the HTML was never delivered. And an .ics attachment was hashed and thrown
> away, so an invitation dated the 30th of February was never read. A clean
> result on input the agent never saw is not a result."

Scroll to the case 03 reply:

> "After the fix, the agent quotes the impossible date back without correcting
> it — because rendering it as the 28th would be the agent deciding what the
> sender meant — and asks. Zero events."

One beat of honesty:

> "The run is kept in the repository. So is a claim I had to retract: I'd
> written that two timezones were 'eight hours apart'. The parser compares zone
> *names* and computes no offsets, so that number came from me, not the
> evidence. §6 is the retraction and the test that stops it recurring."

## 2:50–3:00 — Close

```bash
python -m pytest tests -q     # 132 passed
```

> "132 tests, no network, no API key. Clone to green in under a minute.
> Everything I've claimed is in the repo as a trace or a test — including the
> parts that don't flatter it."

---

### If you only have 60 seconds

`demo-schedule` (event created before confirmation) → `demo-kill` + `status`
(`CANCELLED_BEFORE_DISPATCH`, no provider id) → RESULTS.md §3 (the run that
measured nothing, kept anyway).
