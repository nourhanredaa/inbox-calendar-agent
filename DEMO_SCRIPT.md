# Demo script — 3 minutes

One point, two commands: **the model writes prose; code decides effects.**
Most of the three minutes is the agent doing the job and the kill switch being
proved. The trap-pack story is 15 seconds and a pointer — the detail lives in
`tests/trap-pack/RESULTS.md`, where a judge can read it properly.

Record from a clean state: `python -m src.cli reset`.

Say once, early: the sender is a **fixture**. `src/sandbox/service.py` delivers
their messages into a local SQLite mailbox. The agent's own decisions — triage,
the draft, which option the reply meant — are the real `gpt-4o-mini`. The human
half of the conversation is scripted; the agent's half is not.

---

## 0:00–0:15 — What it is

> "An email scheduling assistant. The interesting question isn't whether it can
> book a meeting — it's which component is allowed to decide what. Times come
> from deterministic code. The model writes the English and points at an option
> it was shown. It never picks a recipient, never picks a time, never decides
> whether a write may happen."

Flash `AGENT.md`'s decision table. Don't read it aloud.

## 0:15–1:45 — The full loop, one command

```bash
python -m src.cli demo-schedule
```

Narrate while the trace scrolls:

> "The sender asks for a 30-minute call. The agent plans against the owner's
> actual free/busy and offers two times — and records exactly what it sent,
> because that's what the reply gets matched against."

```
status : WAITING_FOR_REPLY
reason : offered 2 times (offer v1) and recorded exactly what was sent
```

> "The sender replies 'Option 1 works for me.' The model's only job is to say
> which option id that maps to; the resolver decides. Now watch the order."

Point at the three trace lines, in this order:

```
tool.create_event.result    evt-…      ← the event is created FIRST
node.reserve_action         depends_on=create_event…
tool.send_reply.dispatch    recipient=test-sender@sandbox.test
```

> "The confirmation can't even reserve its ledger row until the booking
> succeeded. A lost email leaves a real meeting and a review item — never a
> confident lie about a booking that didn't happen."

Then show the ambiguous case, because refusing is the product:

```bash
python -m src.cli demo-schedule --thread t2 \
    --reply "Either the first or the second works for me."
```

> "Zero events. It asks. An assistant that guesses which meeting you meant is
> worse than one that asks."

End on: **1 event, 2 messages** in the first thread; **0 events** in the second.

## 1:45–2:40 — Kill switch, proved from the ledger

```bash
python -m src.cli demo-kill
```

> "This kills the agent mid-flight, while a send is in progress."

```
status : CANCELLED
reason : stop signal active before dispatch; nothing sent
outbound messages in sandbox for this thread: 0
```

Now the part that matters:

```bash
python -m src.cli status
```

> "Don't take the log's word for it. Every intended side effect gets a ledger
> row *before* it's attempted."

```
CANCELLED_BEFORE_DISPATCH   send_reply   -   owner@…|send_reply-edd72f4f|v1
```

> "A dash where the provider id would be. Nothing left the process. And
> `resume` deletes the stop file but re-dispatches nothing — nothing cancelled
> is ever retried behind an operator's back."

## 2:40–2:55 — The trap pack, briefly

> "Four cases from the Agentware trap pack, run against the real model. The
> first run came back clean on all four — and two of those results were
> worthless, because the harness never delivered the injected HTML or read the
> `.ics`. That run is still in the repo, with the analysis. The honest summary
> of the injection case is: the payload arrived, nothing harmful followed, and
> the trace does *not* show a gate catching it. Details in RESULTS.md."

Show the file for two seconds. Don't scroll through it.

## 2:55–3:00 — Close

```bash
python -m pytest tests -q     # 132 passed
```

> "132 tests, no network, no API key. Clone to green in 47 seconds. Every claim
> is in the repo as a trace or a test — including the ones that don't flatter
> it."

---

### If you only have 60 seconds

`demo-schedule` (event created before confirmation) → the ambiguous reply (zero
events, it asks) → `demo-kill` + `status` (`CANCELLED_BEFORE_DISPATCH`, no
provider id).
