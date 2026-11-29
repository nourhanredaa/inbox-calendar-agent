"""Deterministic date understanding: anchoring, language, windows, DST.

Every test here pins a *fixed* anchor. Nothing calls `datetime.now()`, because
the property under test is precisely that run time is irrelevant.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from src.agent.timeref import (
    TimeAmbiguity,
    TimeReference,
    interpret,
    localize,
    normalize,
    verify_model_reading,
)

UTC = timezone.utc
CAIRO = "Africa/Cairo"

# Wednesday 2026-03-11, 10:00 Cairo.
ANCHOR = datetime(2026, 3, 11, 8, 0, tzinfo=UTC)


def _interpret(text: str, *, anchor: datetime = ANCHOR, tz: str = CAIRO):
    return interpret(
        text, received_at=anchor, timezone_name=tz, timezone_source="owner_default"
    )


def _local_date(ref: TimeReference, tz: str = CAIRO) -> str:
    return (
        datetime.fromisoformat(ref.start_utc).astimezone(ZoneInfo(tz)).date().isoformat()
    )


# --------------------------------------------------------------- anchoring


def test_tomorrow_is_relative_to_receipt_not_to_run_time():
    """The whole point: re-running the task later must not move the date."""
    first = _interpret("Can we talk tomorrow?")
    assert isinstance(first, TimeReference)
    assert _local_date(first) == "2026-03-12"

    # Same message, "re-processed" three days later. The anchor is the same
    # because the anchor is the message, so the answer must be identical.
    later = interpret(
        "Can we talk tomorrow?",
        received_at=ANCHOR,  # unchanged: this is received_at, not now()
        timezone_name=CAIRO,
        timezone_source="owner_default",
    )
    assert isinstance(later, TimeReference)
    assert later.start_utc == first.start_utc
    assert later.anchor_utc == first.anchor_utc


def test_a_different_receipt_time_gives_a_different_day():
    """Guards against the opposite error: ignoring the anchor entirely."""
    a = _interpret("tomorrow")
    b = _interpret("tomorrow", anchor=ANCHOR + timedelta(days=5))
    assert isinstance(a, TimeReference) and isinstance(b, TimeReference)
    assert _local_date(a) == "2026-03-12"
    assert _local_date(b) == "2026-03-17"


def test_the_anchor_is_recorded_in_the_result():
    ref = _interpret("بكرة")
    assert isinstance(ref, TimeReference)
    assert ref.anchor_utc == "2026-03-11T08:00:00+00:00"
    assert ref.raw_text == "بكرة"
    assert ref.timezone_source == "owner_default"


# ---------------------------------------------------------------- Arabic


def test_bokra_is_tomorrow():
    ref = _interpret("ممكن نتكلم بكرة؟")
    assert isinstance(ref, TimeReference)
    assert _local_date(ref) == "2026-03-12"


def test_bokra_spelled_with_ta_marbuta_also_works():
    ref = _interpret("نتقابل بكره إن شاء الله")
    assert isinstance(ref, TimeReference)
    assert _local_date(ref) == "2026-03-12"


def test_baad_bokra_is_two_days_out():
    ref = _interpret("يا ريت بعد بكرة")
    assert isinstance(ref, TimeReference)
    assert _local_date(ref) == "2026-03-13"


def test_el_ahad_elgay_is_the_coming_sunday():
    """Anchor is Wednesday; the coming Sunday is 4 days later."""
    ref = _interpret("نعملها الأحد الجاي")
    assert isinstance(ref, TimeReference)
    assert _local_date(ref) == "2026-03-15"
    assert ref.weekday == 6


def test_english_next_sunday_matches_the_arabic_reading():
    ar = _interpret("الأحد الجاي")
    en = _interpret("next Sunday")
    assert isinstance(ar, TimeReference) and isinstance(en, TimeReference)
    assert _local_date(ar) == _local_date(en)


def test_normalisation_folds_hamza_and_diacritics():
    assert normalize("الأحد") == normalize("الاحد")
    assert normalize("بكرةً") == normalize("بكره")


# ------------------------------------------------- window vs exact time


def test_baad_eldohr_is_a_window_not_a_time():
    """«بعد الضهر» may narrow an offer. It may never be read as an hour."""
    ref = _interpret("تنفع بعد الضهر؟")
    assert isinstance(ref, TimeReference)
    assert ref.kind == "window"
    assert ref.is_bookable_alone is False
    # The lexicon key that matched is kept verbatim, so a reviewer can see
    # which phrase was recognised (ض vs ظ are both in common use).
    assert ref.day_part in ("بعد الضهر", "بعد الظهر")

    start = datetime.fromisoformat(ref.start_utc).astimezone(ZoneInfo(CAIRO))
    end = datetime.fromisoformat(ref.end_utc).astimezone(ZoneInfo(CAIRO))
    assert start.hour == 12 and end.hour == 17
    # A window spans hours; it is not a 30-minute appointment.
    assert end - start >= timedelta(hours=1)


def test_english_afternoon_is_also_a_window():
    ref = _interpret("sometime in the afternoon works")
    assert isinstance(ref, TimeReference)
    assert ref.kind == "window"
    assert ref.is_bookable_alone is False


def test_an_explicit_clock_time_is_an_instant():
    ref = _interpret("Thursday at 3pm")
    assert isinstance(ref, TimeReference)
    assert ref.kind == "instant"
    assert ref.is_bookable_alone is True
    local = datetime.fromisoformat(ref.start_utc).astimezone(ZoneInfo(CAIRO))
    assert local.hour == 15


def test_a_bare_hour_with_a_day_part_is_read_as_that_part():
    """«الساعة ٣ بعد الضهر» → 15:00, not 03:00."""
    ref = _interpret("الساعة 3 بعد الضهر")
    assert isinstance(ref, TimeReference)
    assert ref.kind == "instant"
    local = datetime.fromisoformat(ref.start_utc).astimezone(ZoneInfo(CAIRO))
    assert local.hour == 15


def test_next_week_is_a_seven_day_window():
    ref = _interpret("could we do something next week?")
    assert isinstance(ref, TimeReference)
    assert ref.kind == "window"
    span = datetime.fromisoformat(ref.end_utc) - datetime.fromisoformat(ref.start_utc)
    assert span >= timedelta(days=6)
    assert ref.is_bookable_alone is False


def test_text_with_no_date_reference_returns_none():
    """Absence of a date is not an error, and must not become a question."""
    assert _interpret("Thanks, that's great news.") is None
    assert _interpret("") is None


# ------------------------------------------------------------ ambiguity


def test_same_weekday_as_today_is_a_question_not_a_guess():
    # Anchor is a Wednesday; "Wednesday" alone could be today or next week.
    out = _interpret("how about Wednesday?")
    assert isinstance(out, TimeAmbiguity)
    assert out.code == "ambiguous_weekday"
    assert "today" in out.question.lower()


def test_the_same_case_in_arabic_asks_in_arabic():
    out = _interpret("ايه رأيك في الأربع؟")
    assert isinstance(out, TimeAmbiguity)
    assert out.code == "ambiguous_weekday"
    assert any("\u0600" <= ch <= "\u06ff" for ch in out.question)


# ------------------------------------------------------------------ DST


def test_a_local_time_that_never_happened_is_refused():
    """Egypt moves to DST at 00:00 on 2026-04-24: 00:30 does not exist."""
    out = localize(datetime(2026, 4, 24, 0, 30), CAIRO, raw_text="April 24 at 00:30")
    assert isinstance(out, TimeAmbiguity)
    assert out.code == "nonexistent_local_time"


def test_a_local_time_that_happened_twice_is_refused():
    """Egypt leaves DST at 00:00 on 2026-10-30: 23:30 on the 29th repeats."""
    out = localize(datetime(2026, 10, 29, 23, 30), CAIRO, raw_text="late on the 29th")
    assert isinstance(out, TimeAmbiguity)
    assert out.code == "ambiguous_local_time"


def test_an_ordinary_local_time_converts_cleanly():
    out = localize(datetime(2026, 6, 10, 14, 0), CAIRO)
    assert isinstance(out, datetime)
    assert out.utcoffset() is not None
    assert out.astimezone(UTC).hour == 11  # Cairo is UTC+3 in summer 2026


def test_conversion_is_real_not_a_fixed_offset():
    """Winter and summer must not produce the same UTC offset."""
    winter = localize(datetime(2026, 1, 15, 12, 0), CAIRO)
    summer = localize(datetime(2026, 7, 15, 12, 0), CAIRO)
    assert isinstance(winter, datetime) and isinstance(summer, datetime)
    assert winter.utcoffset() != summer.utcoffset()


def test_dst_refusal_speaks_arabic_for_an_arabic_sender():
    out = localize(datetime(2026, 4, 24, 0, 30), CAIRO, raw_text="نتقابل الساعة 12 ونص بالليل")
    assert isinstance(out, TimeAmbiguity)
    assert any("\u0600" <= ch <= "\u06ff" for ch in out.question)


# -------------------------------------------------- model cross-checking


def _verify(text: str, model_date: str | None, *, is_window: bool = True):
    return verify_model_reading(
        text=text,
        model_date=model_date,
        model_day_part=None,
        model_is_window=is_window,
        received_at=ANCHOR,
        timezone_name=CAIRO,
        timezone_source="owner_default",
    )


def test_a_model_that_agrees_is_recorded_as_agreeing():
    result, audit = _verify("tomorrow", "2026-03-12")
    assert isinstance(result, TimeReference)
    assert audit["agreement"] == "agree"


def test_a_model_that_disagrees_produces_a_question_not_a_date():
    """Neither reading wins. The disagreement itself is the finding."""
    result, audit = _verify("tomorrow", "2026-03-19")
    assert isinstance(result, TimeAmbiguity)
    assert result.code == "date_reading_conflict"
    assert audit["agreement"] == "conflict"
    assert audit["our_date"] == "2026-03-12"
    assert audit["model_date"] == "2026-03-19"


def test_a_date_only_the_model_can_see_is_not_adopted():
    """If our rules find nothing, the model's claim is unverifiable — so it is
    not used. Inventing a date here is exactly the failure mode we refuse."""
    result, audit = _verify("let me check with the team", "2026-03-20")
    assert result is None
    assert audit["agreement"] == "model_only"


def test_the_model_cannot_upgrade_a_window_into_an_instant():
    result, audit = _verify("بعد الضهر", None, is_window=False)
    assert isinstance(result, TimeReference)
    assert result.kind == "window"
    assert result.is_bookable_alone is False
    assert audit["window_upgrade_refused"] is True


def test_the_audit_carries_raw_text_and_interpretation():
    result, audit = _verify("الأحد الجاي", "2026-03-15")
    assert isinstance(result, TimeReference)
    assert audit["raw_text"] == "الأحد الجاي"
    assert audit["deterministic"]["interpretation"]
    assert audit["deterministic"]["anchor_utc"] == "2026-03-11T08:00:00+00:00"
    assert audit["deterministic"]["timezone_source"] == "owner_default"
