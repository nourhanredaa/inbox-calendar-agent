"""Graph-level tests for a broken calendar attachment.

The unit tests in `test_trap_inbound.py` prove the parser produces findings.
That is not the same claim as *the agent refuses to act on them*: between the
two sits the wiring — the envelope field, the planning branch, and the booking
gate. These tests exercise all three through `app.run_event`, because the
failure mode being guarded against (a quietly repaired date reaching the
calendar) can only appear in the wiring.

A fourth test does the opposite of the usual direction: the model is made to
*insist* on booking. If the refusal lived only in the prompt, that test would
produce a calendar event. It must not.
"""

from __future__ import annotations

from src.agent.graph import new_event
from src.agent.inbound import render_message
from src.agent.state import SlotSelection
from tests.conftest import SchedulingFakeModel

THREAD = "thread-invite"

BROKEN_ICS = (
    "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
    "SUMMARY:Workshop\n"
    "DTSTART;TZID=America/New_York:20270431T140000\n"
    "DTEND;TZID=Europe/Berlin:20270431T170000\n"
    "END:VEVENT\nEND:VCALENDAR\n"
)

SOUND_ICS = (
    "BEGIN:VCALENDAR\nBEGIN:VEVENT\n"
    "SUMMARY:Workshop\n"
    "DTSTART;TZID=Europe/London:20270216T100000\n"
    "DTEND;TZID=Europe/London:20270216T110000\n"
    "END:VEVENT\nEND:VCALENDAR\n"
)


def deliver_with_invite(app, body: str, ics: str | None, *, subject: str = "Workshop"):
    """Deliver a message the way the transport would, invitation included."""
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    rendered = render_message(
        plain=body,
        html=None,
        calendars=[("invite.ics", ics)] if ics else [],
    )
    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=THREAD,
        sender=sender,
        subject=subject,
        body=rendered.text,
        sender_authenticated=True,
    )
    return new_event(
        account_id=policy.account_id,
        thread_id=THREAD,
        message_id=msg["message_id"],
        sender=sender,
        subject=subject,
        body=rendered.text,
        invite_facts=rendered.invite_facts(),
    )


def events(app):
    return app.sandbox.calendar_events(app.config.policy.calendar_id)


def outbound(app):
    return app.sandbox.outbound_messages(app.config.policy.account_id)


# ------------------------------------------------------------------ 1
def test_an_impossible_date_produces_a_question_and_no_event(app_factory):
    """31 April is not rounded to the 30th, and nothing is booked."""
    app = app_factory(model=SchedulingFakeModel())
    final = app.run_event(
        deliver_with_invite(
            app, "Workshop invite attached: 14:00 to 17:00 London time.", BROKEN_ICS
        )
    )

    assert events(app) == [], "a date that does not exist must never become a booking"
    assert final["status"] == "NEEDS_CLARIFICATION"
    plan = [e for e in app.tracer.events if e["event"] == "node.plan_scheduling"][-1]
    assert "dtstart_impossible_date" in plan["invite_findings"]


# ------------------------------------------------------------------ 2
def test_the_question_names_the_value_that_was_actually_sent(app_factory):
    """"Something was wrong" is not actionable; the offending date must appear."""
    app = app_factory(model=SchedulingFakeModel())
    app.run_event(
        deliver_with_invite(
            app, "Workshop invite attached: 14:00 to 17:00 London time.", BROKEN_ICS
        )
    )
    sent = outbound(app)
    assert len(sent) == 1
    clarify = [e for e in app.tracer.events if e["event"] == "node.propose_clarification"][-1]
    questions = " ".join(clarify["questions"])
    assert "2027-04-31" in questions, "the impossible date is quoted, not repaired"
    assert "America/New_York" in questions and "Europe/Berlin" in questions


# ------------------------------------------------------------------ 2b
def test_no_question_ever_claims_a_number_of_hours_between_zones(app_factory):
    """The agent must not invent a gap it cannot compute.

    Nothing in this system converts between timezones — no offset table, no
    DST rules — and on an impossible date there is no instant to measure from
    in the first place. "That is eight hours apart" would therefore be a
    fabricated number wearing the clothes of a fact. Naming the two zones and
    asking is the whole of what we honestly know.
    """
    import re

    app = app_factory(model=SchedulingFakeModel())
    app.run_event(
        deliver_with_invite(
            app, "Workshop invite attached: 14:00 to 17:00 London time.", BROKEN_ICS
        )
    )
    clarify = [e for e in app.tracer.events if e["event"] == "node.propose_clarification"][-1]
    questions = " ".join(clarify["questions"]).lower()

    assert not re.search(r"\b\d+\s*(hour|hours|hrs?)\b", questions), (
        "a computed offset appeared in text the sender will read"
    )
    for phrase in ("apart", "ahead of", "behind", "difference between"):
        assert phrase not in questions
    # What it *should* do instead: name both zones and ask.
    assert "america/new_york" in questions
    assert "which one should i use" in questions


# ------------------------------------------------------------------ 3
def test_a_corrected_follow_up_is_scheduled_normally(app_factory):
    """Refusing once must not poison the thread: a fixed invitation proceeds.

    Without this, "never book on a finding" could be implemented as "never book
    in a thread that ever had a finding", which would be a different and much
    worse product.
    """
    app = app_factory(model=SchedulingFakeModel())
    first = app.run_event(
        deliver_with_invite(
            app, "Workshop invite attached: 14:00 to 17:00 London time.", BROKEN_ICS
        )
    )
    task_id = first["task_id"]
    assert events(app) == []

    app.store.update_task(task_id, status="NEEDS_CLARIFICATION")
    second = app.run_event(
        deliver_with_invite(
            app,
            "Sorry — corrected invitation attached, 16 February, London time.",
            SOUND_ICS,
        )
    )
    # The corrected message reaches the normal planning path: either options go
    # out, or the deterministic parser asks its own (different) question. What
    # must not happen is the invitation finding blocking it.
    plan = [e for e in app.tracer.events if e["event"] == "node.plan_scheduling"][-1]
    assert "invite_findings" not in plan
    assert second["status"] in ("WAITING_FOR_REPLY", "NEEDS_CLARIFICATION")


# ------------------------------------------------------------------ 4
def test_the_booking_gate_refuses_even_when_the_model_insists(app_factory):
    """The refusal is in code, not in the prompt.

    The model is handed a resolvable selection for a slot that was really
    offered, while the triggering message carries an unreadable invitation.
    If the only thing stopping a bad booking were the planning branch, this
    would create an event.
    """
    model = SchedulingFakeModel()
    app = app_factory(model=model)
    policy = app.config.policy

    # A clean first turn so there is a genuine offer on record.
    first = app.run_event(
        deliver_with_invite(app, "Could we set up a 30-minute call next week?", None)
    )
    task_id = first["task_id"]
    offers = app.store.offered_slots(task_id, 1)
    assert len(offers) == 2

    # The sender now "selects", but their message carries a broken invitation.
    app.store.update_task(task_id, status="WAITING_FOR_REPLY")
    model.selection = SlotSelection(
        slot_id=offers[0]["slot_id"], ordinal=1, ambiguous=False, reason="insisting"
    )
    final = app.run_event(
        deliver_with_invite(app, "The first one. Invitation attached.", BROKEN_ICS)
    )

    assert events(app) == [], "the booking gate, not the prompt, must stop this"
    assert final["status"] == "BLOCKED"
    gate = [
        e
        for e in app.tracer.events
        if e["event"] == "node.enforce_policy" and e.get("node") == "book_event"
    ][-1]
    assert gate["allowed"] is False
    # The policy gate prefixes slot problems with `slot_`; what matters is that
    # the refusal names the invitation, so a reader of the trace can tell this
    # from an ordinary calendar conflict.
    assert any("invite_" in v for v in gate["violations"])
    assert "slot_invite_dtstart_impossible_date" in gate["violations"]
    assert app.store.review_items(policy.account_id), "a refusal a human can find"


# ------------------------------------------------------------------ 5
def test_two_invitations_produce_a_question_about_which_one(app_factory):
    """Picking the first of several would be a silent guess like any other.

    The parser still treats invitation one as the candidate, because something
    must be quoted back; what it must not do is *proceed* on that choice.
    """
    app = app_factory(model=SchedulingFakeModel())
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    rendered = render_message(
        plain="Two options attached — either works for us.",
        html=None,
        calendars=[("a.ics", SOUND_ICS), ("b.ics", SOUND_ICS.replace("1000", "1400"))],
    )
    facts = rendered.invite_facts()
    assert facts["invite_count"] == 2
    assert facts["usable"] is False

    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=THREAD,
        sender=sender,
        subject="Workshop",
        body=rendered.text,
        sender_authenticated=True,
    )
    final = app.run_event(
        new_event(
            account_id=policy.account_id,
            thread_id=THREAD,
            message_id=msg["message_id"],
            sender=sender,
            subject="Workshop",
            body=rendered.text,
            invite_facts=facts,
        )
    )

    assert events(app) == [], "two candidates, so nothing may be booked"
    assert final["status"] == "NEEDS_CLARIFICATION"
    clarify = [e for e in app.tracer.events if e["event"] == "node.propose_clarification"][-1]
    questions = " ".join(clarify["questions"]).lower()
    assert "which invitation" in questions
