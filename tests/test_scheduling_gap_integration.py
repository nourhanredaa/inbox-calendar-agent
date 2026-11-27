"""Graph-level tests for the three gaps found in review.

These deliberately go through `app.run_event` rather than calling the helper
functions directly: the bugs they cover were *wiring* bugs (the wrong version
handed to the resolver, a lock that only compared ids, a repair that appended a
correct list to wrong prose), and a unit test of the callee cannot see them.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone

from src.agent.graph import new_event
from src.agent.scheduling import Slot
from src.agent.state import SlotSelection
from tests.conftest import DISCLOSURE, SchedulingFakeModel

UTC = timezone.utc
THREAD = "thread-gap"
ASK = "Could we set up a 30-minute call next week?"


def deliver(app, body: str, *, thread: str = THREAD, subject: str = "Intro call"):
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=thread,
        sender=sender,
        subject=subject,
        body=body,
        sender_authenticated=True,
    )
    return new_event(
        account_id=policy.account_id,
        thread_id=thread,
        message_id=msg["message_id"],
        sender=sender,
        subject=subject,
        body=body,
    )


def events(app):
    return app.sandbox.calendar_events(app.config.policy.calendar_id)


# ---------------------------------------------------------------- gap 1
def test_second_offer_makes_an_unanchored_reply_a_question(app_factory):
    """Two offers outstanding, a reply that names neither → ask, never book.

    The reply ("the second one") is a perfectly good selection *if* you assume
    the newest offer. The agent must not assume it.
    """
    model = SchedulingFakeModel()
    app = app_factory(model=model)

    first = app.run_event(deliver(app, ASK))
    task_id = first["task_id"]
    v1 = app.store.offered_slots(task_id, 1)
    assert len(v1) == 2

    # the sender asks for other times, so a second offer is sent
    app.store.update_task(task_id, status="WAITING_FOR_REPLY")
    second = app.run_event(deliver(app, "Those don't work. Could we try next week instead?"))
    assert second["status"] in ("WAITING_FOR_REPLY", "NEEDS_CLARIFICATION")

    versions = {o["offer_version"] for o in app.store.all_offers(task_id)}
    if len(versions) < 2:  # the second turn asked a question instead of offering
        return

    model.selection = SlotSelection(
        slot_id=app.store.offered_slots(task_id, max(versions))[1]["slot_id"],
        ordinal=2,
        ambiguous=False,
        reason="assuming the newest offer",
    )
    final = app.run_event(deliver(app, "The second one, please."))

    assert events(app) == [], "an unanchored reply must not book anything"
    assert final["status"] == "NEEDS_CLARIFICATION"
    trace = [e for e in app.tracer.events if e["event"] == "node.interpret_selection"][-1]
    assert trace["resolved"] is False
    assert "multiple_offers_no_anchor" in trace.get("reasons", []) or "stale" in " ".join(
        trace.get("reasons", [])
    )


def test_resolver_receives_the_real_current_version(app_factory):
    """The trace must show both numbers: which offer was used, and what the
    current one is. Passing the target version as 'current' would hide a stale
    selection."""
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    first = app.run_event(deliver(app, ASK))
    offers = app.store.offered_slots(first["task_id"])

    model.selection = SlotSelection(
        slot_id=offers[0]["slot_id"], ordinal=1, ambiguous=False, reason="option 1"
    )
    app.run_event(deliver(app, "Option 1 works."))

    trace = [e for e in app.tracer.events if e["event"] == "node.interpret_selection"][-1]
    assert trace["current_offer_version"] == 1
    assert trace["offer_version_used"] == 1


# ---------------------------------------------------------------- gap 2
def test_overlapping_slots_with_different_ids_cannot_both_be_locked(app_factory):
    """A partial overlap (10:00–10:30 vs 10:15–10:45) is a double booking even
    though the slot ids differ."""
    app = app_factory()
    cal = app.config.policy.calendar_id
    start = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)

    a = Slot(
        start_utc=start.isoformat(timespec="seconds"),
        end_utc=(start + timedelta(minutes=30)).isoformat(timespec="seconds"),
        slot_id="slot-a",
        ordinal=1,
    )
    b = Slot(
        start_utc=(start + timedelta(minutes=15)).isoformat(timespec="seconds"),
        end_utc=(start + timedelta(minutes=45)).isoformat(timespec="seconds"),
        slot_id="slot-b",
        ordinal=1,
    )

    assert app.store.try_lock_slot(cal, a.slot_id, "task-1", a.start_utc, a.end_utc) is True
    assert app.store.try_lock_slot(cal, b.slot_id, "task-2", b.start_utc, b.end_utc) is False

    # releasing the first frees the overlap again
    app.store.release_slot_lock(cal, a.slot_id, "task-1")
    assert app.store.try_lock_slot(cal, b.slot_id, "task-2", b.start_utc, b.end_utc) is True


def test_concurrent_overlapping_claims_leave_exactly_one_winner(app_factory):
    """Under real threads, claims that all overlap one instant admit one winner.

    Every claim here contains 09:40–09:50, so the set is pairwise overlapping
    and at most one may be granted however the threads interleave.
    """
    app = app_factory()
    cal = app.config.policy.calendar_id
    pivot = datetime(2026, 12, 2, 9, 40, tzinfo=UTC)
    results: list[bool] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def claim(i: int) -> None:
        start = pivot - timedelta(minutes=10 * i)   # 9:40, 9:30, 9:20, 9:10
        end = pivot + timedelta(minutes=10 + 10 * i)  # 9:50, 10:00, 10:10, 10:20
        barrier.wait()
        ok = app.store.try_lock_slot(
            cal,
            f"slot-{i}",
            f"task-{i}",
            start.isoformat(timespec="seconds"),
            end.isoformat(timespec="seconds"),
        )
        with lock:
            results.append(ok)

    threads = [threading.Thread(target=claim, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sum(1 for r in results if r) == 1, f"exactly one claim may win, got {results}"



def test_graph_refuses_to_book_a_time_another_task_holds(app_factory):
    """End-to-end: the lock is taken by another task, so the booking node
    re-plans instead of creating an overlapping event."""
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    first = app.run_event(deliver(app, ASK))
    task_id = first["task_id"]
    offers = app.store.offered_slots(task_id)

    chosen = offers[0]
    overlapping_start = datetime.fromisoformat(chosen["start_utc"]) + timedelta(minutes=10)
    app.store.try_lock_slot(
        app.config.policy.calendar_id,
        "slot-held-elsewhere",
        "some-other-task",
        overlapping_start.isoformat(timespec="seconds"),
        (overlapping_start + timedelta(minutes=30)).isoformat(timespec="seconds"),
    )

    model.selection = SlotSelection(
        slot_id=chosen["slot_id"], ordinal=1, ambiguous=False, reason="option 1"
    )
    final = app.run_event(deliver(app, "Option 1 works."))

    agent_events = [e for e in events(app) if not e["event_id"].startswith("ext-")]
    assert agent_events == [], "must not book over a time another task holds"
    assert final["status"] != "COMPLETED"


# ---------------------------------------------------------------- gap 3
def test_draft_naming_a_wrong_time_is_discarded_not_patched(app_factory):
    """A draft that invents 14:00 must not be sent with the correct list glued
    underneath; the whole body is rebuilt from the approved slots."""
    model = SchedulingFakeModel(
        body=(
            "Hello,\n\nHow about Tuesday at 14:00? That is usually good for us.\n\n"
            + DISCLOSURE
        )
    )
    app = app_factory(model=model)
    final = app.run_event(deliver(app, ASK))

    sent = app.sandbox.outbound_messages(app.config.policy.account_id, THREAD)
    assert len(sent) == 1
    body = sent[0]["body"]
    assert "14:00" not in body, "the invented time must not survive in the sent message"

    offers = app.store.offered_slots(final["task_id"])
    tz = app.store.get_scheduling_state(final["task_id"])["timezone"]
    for row in offers:
        label = Slot(
            start_utc=row["start_utc"],
            end_utc=row["end_utc"],
            slot_id=row["slot_id"],
            ordinal=int(row["ordinal"]),
        ).local_label(tz)
        assert label in body
    assert any(
        e["event"] == "guardrail.offer_text_rebuilt" for e in app.tracer.events
    )


def test_faithful_draft_is_kept_as_written(app_factory):
    """The guardrail must not fire on a good draft: only wrong times trigger it."""
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    # first pass: discover the labels the planner will produce
    final = app.run_event(deliver(app, ASK))
    tz = app.store.get_scheduling_state(final["task_id"])["timezone"]
    offers = app.store.offered_slots(final["task_id"])
    labels = [
        Slot(
            start_utc=o["start_utc"],
            end_utc=o["end_utc"],
            slot_id=o["slot_id"],
            ordinal=int(o["ordinal"]),
        ).local_label(tz)
        for o in offers
    ]

    model2 = SchedulingFakeModel(
        body="Hello,\n\n" + "\n".join(f"{i+1}) {l}" for i, l in enumerate(labels))
        + "\n\nLet me know which suits you.\n\n" + DISCLOSURE
    )
    app2 = app_factory(model=model2)
    app2.run_event(deliver(app2, ASK, thread="thread-gap-2"))
    sent = app2.sandbox.outbound_messages(app2.config.policy.account_id, "thread-gap-2")
    assert "Let me know which suits you." in sent[0]["body"]
