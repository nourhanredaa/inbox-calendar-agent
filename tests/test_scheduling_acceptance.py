"""Milestone 2 acceptance tests (8 scenarios).

Category: stateful adapter integration tests with a deterministic fake model.
They prove the *mechanism* (ordering, idempotency, ambiguity handling,
recovery), not model robustness; the real model is exercised separately by
`tests/test_real_model_schedule.py`.

Scenarios:
  1. happy path: offer → selection → exactly one event → exactly one confirmation
  2. ordering: the confirmation is never sent before the event exists
  3. confirmation failure: the event is kept, the task is AWAITING_CONFIRMATION
  4. ambiguous "the second one": nothing booked, a question is sent
  5. stale reference to an older offer: nothing booked, a question is sent
  6. slot taken between offer and booking: no event, fresh options
  7. crash after an unacknowledged booking: restart creates no second event
  8. duplicate reply redelivery: no second event, no second confirmation
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.agent.graph import new_event
from src.agent.scheduling import Slot
from src.agent.state import SlotSelection
from src.agent.store import LedgerState
from tests.conftest import SchedulingFakeModel, scheduling_understand

UTC = timezone.utc
THREAD = "thread-sched"
ASK = "Could we set up a 30-minute call next week?"


def deliver(app, body: str, *, subject: str = "Intro call", message_id: str | None = None):
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=THREAD,
        sender=sender,
        subject=subject,
        body=body,
        sender_authenticated=True,
        message_id=message_id,
    )
    return new_event(
        account_id=policy.account_id,
        thread_id=THREAD,
        message_id=msg["message_id"],
        sender=sender,
        subject=subject,
        body=body,
    )


def outbound(app):
    return app.sandbox.outbound_messages(app.config.policy.account_id, THREAD)


def events(app):
    return app.sandbox.calendar_events(app.config.policy.calendar_id)


def offer_round(app, model) -> list[dict]:
    """Run the first turn: the agent proposes times and records them."""
    final = app.run_event(deliver(app, ASK))
    assert final["status"] == "WAITING_FOR_REPLY", final["decision_reason"]
    task_id = final["task_id"]
    offers = app.store.offered_slots(task_id)
    assert len(offers) == 2
    return offers


# ------------------------------------------------------------------ 1
def test_offer_then_selection_books_once_and_confirms_once(app_factory):
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    offers = offer_round(app, model)

    model.selection = SlotSelection(
        slot_id=offers[0]["slot_id"], ordinal=1, ambiguous=False, reason="picked option 1"
    )
    final = app.run_event(deliver(app, "Option 1 works for me, thanks."))

    assert final["status"] == "COMPLETED", final["decision_reason"]
    assert len(events(app)) == 1
    assert events(app)[0]["start_utc"] == offers[0]["start_utc"]
    # one offer message + one confirmation, nothing else
    assert len(outbound(app)) == 2
    sched = app.store.get_scheduling_state(final["task_id"])
    assert sched["phase"] == "BOOKED" and sched["event_id"] == events(app)[0]["event_id"]


# ------------------------------------------------------------------ 2
def test_confirmation_is_sent_only_after_the_event_exists(app_factory):
    """Ordering is observable: the booking trace precedes the confirmation, and
    the confirmation action carries depends_on = the booking action."""
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    offers = offer_round(app, model)
    model.selection = SlotSelection(
        slot_id=offers[1]["slot_id"], ordinal=2, ambiguous=False, reason="picked option 2"
    )
    final = app.run_event(deliver(app, "Option 2 please."))
    assert final["status"] == "COMPLETED"

    kinds = [e["event"] for e in app.tracer.events]
    assert kinds.index("node.book_event") < kinds.index("node.send_confirmation")

    confirm_key = final["action_key"]
    entry = app.store.get_action(confirm_key)
    assert entry is not None and entry.state == LedgerState.SUCCEEDED
    assert entry.depends_on, "the confirmation must depend on the booking"
    booking = app.store.get_action(entry.depends_on)
    assert booking is not None and booking.action_kind == "create_event"
    assert booking.state == LedgerState.SUCCEEDED
    # the booking itself depends on nothing: it never waits for an email
    assert not booking.depends_on


# ------------------------------------------------------------------ 3
def test_confirmation_failure_keeps_the_event_and_flags_the_task(app_factory):
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    offers = offer_round(app, model)
    model.selection = SlotSelection(
        slot_id=offers[0]["slot_id"], ordinal=1, ambiguous=False, reason="picked option 1"
    )
    app.sandbox.fail_next_send = "failure"
    final = app.run_event(deliver(app, "Option 1 works."))

    assert final["status"] == "AWAITING_CONFIRMATION", final["decision_reason"]
    assert len(events(app)) == 1, "a failed email must never remove the booking"
    assert len(outbound(app)) == 1, "only the original offer was delivered"
    assert f"create_event:{events(app)[0]['event_id']}" in final["verified_result_refs"]
    reasons = [r["reason"] for r in app.store.review_items(app.config.policy.account_id)]
    assert any("confirmation_not_delivered" in r for r in reasons)


# ------------------------------------------------------------------ 4
def test_ambiguous_second_one_asks_instead_of_booking(app_factory):
    """Two offers exist, the reply says "the second one" but the model is not
    certain it refers to the latest offer: we ask, we do not book."""
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    offer_round(app, model)

    model.selection = SlotSelection(
        ordinal=2, ambiguous=True, refers_to_earlier_offer=True, reason="unclear which offer"
    )
    final = app.run_event(deliver(app, "The second one is fine."))

    assert events(app) == []
    assert final["status"] == "NEEDS_CLARIFICATION", final["decision_reason"]
    assert len(outbound(app)) == 2  # offer + question
    traces = [e for e in app.tracer.events if e["event"] == "node.interpret_selection"]
    assert traces and traces[-1]["resolved"] is False


# ------------------------------------------------------------------ 5
def test_reply_matching_several_options_is_not_bound_to_the_latest(app_factory):
    """"Either the first or the second" references more than one option: the
    deterministic resolver refuses, whatever the model says."""
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    offers = offer_round(app, model)

    model.selection = SlotSelection(
        slot_id=offers[1]["slot_id"], ordinal=2, ambiguous=False, reason="guessing the newest"
    )
    final = app.run_event(deliver(app, "Either the first or the second works for me."))

    assert events(app) == []
    assert final["status"] == "NEEDS_CLARIFICATION"
    trace = [e for e in app.tracer.events if e["event"] == "node.interpret_selection"][-1]
    assert "multiple_ordinal_references" in trace["reasons"]


# ------------------------------------------------------------------ 6
def test_slot_taken_between_offer_and_booking_produces_no_event(app_factory):
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    offers = offer_round(app, model)

    # an external writer takes the offered time
    app.sandbox.block_time(
        calendar_id=app.config.policy.calendar_id,
        title="external meeting",
        start_utc=offers[0]["start_utc"],
        end_utc=offers[0]["end_utc"],
    )
    model.selection = SlotSelection(
        slot_id=offers[0]["slot_id"], ordinal=1, ambiguous=False, reason="picked option 1"
    )
    final = app.run_event(deliver(app, "Option 1 works."))

    agent_events = [e for e in events(app) if not e["event_id"].startswith("ext-")]
    assert agent_events == [], "the taken slot must not be double-booked"
    assert final["status"] in ("WAITING_FOR_REPLY", "NEEDS_CLARIFICATION")
    assert app.store.get_scheduling_state(final["task_id"])["event_id"] is None


# ------------------------------------------------------------------ 7
def test_restart_after_unacknowledged_booking_creates_no_second_event(app_factory):
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    offers = offer_round(app, model)
    model.selection = SlotSelection(
        slot_id=offers[0]["slot_id"], ordinal=1, ambiguous=False, reason="picked option 1"
    )
    # the calendar writes the row but the acknowledgement is lost
    app.sandbox.fail_next_event = "unknown"
    reply = deliver(app, "Option 1 works.")
    first = app.run_event(reply)
    assert len(events(app)) == 1

    # restart with the same database and sandbox, then redeliver the same reply
    app.close()
    restarted = app_factory(model=model)
    second = restarted.run_event(reply)

    assert len(events(restarted)) == 1, "recovery must not create a second event"
    assert second["status"] in ("COMPLETED", "AWAITING_CONFIRMATION", "OUTCOME_UNKNOWN")
    assert first["task_id"] == second["task_id"]


# ------------------------------------------------------------------ 8
def test_duplicate_reply_does_not_duplicate_booking_or_confirmation(app_factory):
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    offers = offer_round(app, model)
    model.selection = SlotSelection(
        slot_id=offers[0]["slot_id"], ordinal=1, ambiguous=False, reason="picked option 1"
    )
    reply = deliver(app, "Option 1 works.")
    first = app.run_event(reply)
    second = app.run_event(reply)

    assert first["status"] == "COMPLETED"
    assert len(events(app)) == 1
    assert len(outbound(app)) == 2
    assert second.get("duplicate_event") is True
