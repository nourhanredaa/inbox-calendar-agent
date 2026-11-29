"""Category: pure unit tests for the deterministic scheduling core.

No model, no I/O, no database. These pin down the rules that must hold whatever
the model says: slot generation inside policy, refusal to guess a timezone or a
duration, and the conservative resolution of "which option did they mean?".
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.agent.config import PolicyConfig
from src.agent.scheduling import (
    ClarificationNeeded,
    Constraints,
    Slot,
    candidate_slots,
    parse_constraints,
    resolve_selection,
    slot_identity,
    slots_block,
    validate_slot,
)

UTC = timezone.utc
POLICY = PolicyConfig()
# a Monday 08:00 UTC (10:00 Africa/Cairo)
NOW = datetime(2026, 3, 2, 6, 0, tzinfo=UTC)


def constraints(**over) -> Constraints:
    base = dict(
        timezone=POLICY.timezone,
        duration_minutes=POLICY.meeting_minutes,
        earliest_utc=NOW.isoformat(timespec="seconds"),
        latest_utc=(NOW + timedelta(days=5)).isoformat(timespec="seconds"),
    )
    base.update(over)
    return Constraints(**base)


# ------------------------------------------------------------- parsing
def test_clock_time_without_timezone_is_a_clarification_not_a_guess():
    out = parse_constraints("Can we meet Thursday at 3?", NOW, policy=POLICY)
    assert isinstance(out, ClarificationNeeded)
    assert "ambiguous_timezone" in out.reasons
    assert out.questions and "timezone" in out.questions[0].lower()


def test_no_clock_time_uses_the_owner_timezone_and_says_so():
    out = parse_constraints("Could we meet sometime next week?", NOW, policy=POLICY)
    assert isinstance(out, Constraints)
    assert out.timezone == POLICY.timezone
    # Notes are an unordered audit trail, not a single sentence: the relative
    # date layer adds its own entries. What matters is that the owner-timezone
    # decision is recorded somewhere in it.
    assert any("owner" in note for note in out.notes)



def test_explicit_timezone_in_the_text_is_honoured():
    out = parse_constraints("Thursday at 3pm Europe/London please", NOW, policy=POLICY)
    assert isinstance(out, Constraints)
    assert out.timezone == "Europe/London"


def test_impossible_duration_is_refused():
    out = parse_constraints("Let's do a 900 minute call", NOW, policy=POLICY)
    assert isinstance(out, ClarificationNeeded)
    assert "impossible_duration" in out.reasons


def test_malformed_date_is_refused():
    out = parse_constraints("How about 2026-13-45?", NOW, policy=POLICY)
    assert isinstance(out, ClarificationNeeded)
    assert "malformed_date" in out.reasons


# ---------------------------------------------------------- candidates
def test_candidates_are_inside_working_hours_on_weekdays():
    slots = candidate_slots(constraints(), busy=[], policy=POLICY, now=NOW, limit=4)
    assert slots
    for slot in slots:
        assert validate_slot(slot, POLICY, NOW) == []


def test_candidates_respect_the_buffer_around_busy_blocks():
    first = candidate_slots(constraints(), busy=[], policy=POLICY, now=NOW, limit=1)[0]
    busy = [{"start": first.start_utc, "end": first.end_utc}]
    after = candidate_slots(constraints(), busy=busy, policy=POLICY, now=NOW, limit=1)
    assert after and after[0].slot_id != first.slot_id
    gap = after[0].start_dt - first.end_dt
    assert gap >= timedelta(minutes=POLICY.buffer_minutes)


def test_slot_ids_are_stable_and_ordinals_are_chronological():
    slots = candidate_slots(constraints(), busy=[], policy=POLICY, now=NOW, limit=3)
    again = candidate_slots(constraints(), busy=[], policy=POLICY, now=NOW, limit=3)
    assert [s.slot_id for s in slots] == [s.slot_id for s in again]
    assert [s.ordinal for s in slots] == [1, 2, 3]
    assert slots == sorted(slots, key=lambda s: s.start_utc)
    assert slots[0].slot_id == slot_identity(slots[0].start_utc, slots[0].end_utc)


def test_a_slot_in_the_past_never_validates():
    past = Slot(
        start_utc=(NOW - timedelta(days=1)).isoformat(timespec="seconds"),
        end_utc=(NOW - timedelta(days=1) + timedelta(minutes=30)).isoformat(timespec="seconds"),
    )
    assert "slot_in_the_past" in validate_slot(past, POLICY, NOW)


# ----------------------------------------------------------- selection
def offered_pair() -> list[Slot]:
    return candidate_slots(constraints(), busy=[], policy=POLICY, now=NOW, limit=2)


def resolve(text: str, **over):
    offered = over.pop("offered", None) or offered_pair()
    kwargs = dict(
        offered=offered,
        current_proposal_version=1,
        offered_proposal_version=1,
        message_text=text,
    )
    kwargs.update(over)
    return resolve_selection(**kwargs)


def test_explicit_option_number_resolves():
    offered = offered_pair()
    out = resolve("Option 2 works", offered=offered, model_slot_id=offered[1].slot_id,
                  model_ordinal=2)
    assert out.resolved and out.slot.slot_id == offered[1].slot_id


def test_two_ordinal_references_never_resolve():
    offered = offered_pair()
    out = resolve("the first or the second is fine", offered=offered,
                  model_slot_id=offered[0].slot_id, model_ordinal=1)
    assert not out.resolved
    assert "multiple_ordinal_references" in out.reasons
    assert out.question


def test_a_reply_to_an_older_offer_is_not_bound_to_the_newest():
    offered = offered_pair()
    out = resolve_selection(
        offered=offered,
        current_proposal_version=2,
        offered_proposal_version=1,
        model_slot_id=offered[1].slot_id,
        model_ordinal=2,
        message_text="the second one",
    )
    assert not out.resolved
    assert "stale_proposal_version" in out.reasons


def test_model_ambiguity_flag_is_always_respected():
    offered = offered_pair()
    out = resolve("sure, that one", offered=offered, model_slot_id=offered[0].slot_id,
                  model_ambiguous=True)
    assert not out.resolved
    assert "model_reported_ambiguous" in out.reasons


def test_model_slot_id_outside_the_offer_is_discarded():
    out = resolve("yes please", model_slot_id="slot-deadbeef")
    assert not out.resolved
    assert "unknown_slot_id" in out.reasons


def test_text_and_model_disagreement_asks_instead_of_choosing():
    offered = offered_pair()
    out = resolve("the first one", offered=offered, model_slot_id=offered[1].slot_id,
                  model_ordinal=2)
    assert not out.resolved
    assert "model_text_disagreement" in out.reasons


def test_no_offers_on_record_asks_to_propose():
    out = resolve_selection(
        offered=[], current_proposal_version=1, offered_proposal_version=1,
        message_text="the second one",
    )
    assert not out.resolved and "no_offered_slots" in out.reasons


def test_slots_block_is_stable_and_numbered():
    offered = offered_pair()
    text = slots_block(offered, POLICY.timezone)
    assert text.splitlines()[0].startswith("1) ")
    assert text == slots_block(list(reversed(offered)), POLICY.timezone)
