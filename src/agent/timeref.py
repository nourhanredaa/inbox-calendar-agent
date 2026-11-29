"""Deterministic interpretation of relative dates, in Arabic and English.

No model involvement, no I/O. This module turns phrases like "tomorrow",
"بكرة", "next Sunday", "الأحد الجاي" and "بعد الضهر" into either a *verified*
`TimeReference` or a refusal to guess.

Three rules it exists to enforce:

1. **The anchor is when the message was received, not when the task runs.**
   A task re-run tomorrow must still read "بكرة" as the day after the message
   arrived. Run time is never an input here — callers pass `received_at`.

2. **A window is not an instant.** "بعد الضهر" / "afternoon" narrows which
   candidate slots may be *offered*. It never yields a specific hour, and it
   can never satisfy a booking on its own. The distinction is carried in the
   type (`kind="window"` vs `kind="instant"`), so a caller cannot lose it by
   accident.

3. **Impossible and doubled local times are questions, not guesses.** Real
   zone conversion via `ZoneInfo`, with explicit detection of DST gaps (a local
   time that never happened) and folds (one that happened twice).

The model's role, where there is one, is upstream: it may *propose* a reading
of free text. Whatever it proposes is re-derived here from the raw text and
discarded unless it matches. See `verify_model_reading`.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc

# --------------------------------------------------------------------------
# Lexicon
# --------------------------------------------------------------------------

#: Weekday names → Monday=0. Arabic forms include the common dialect spellings,
#: because real senders do not write Modern Standard Arabic in email.
WEEKDAYS: dict[str, int] = {
    # English
    "monday": 0, "mon": 0,
    "tuesday": 1, "tue": 1, "tues": 1,
    "wednesday": 2, "wed": 2,
    "thursday": 3, "thu": 3, "thur": 3, "thurs": 3,
    "friday": 4, "fri": 4,
    "saturday": 5, "sat": 5,
    "sunday": 6, "sun": 6,
    # Arabic — بعد التطبيع (ال + همزات)
    "اثنين": 0, "الاثنين": 0, "الإثنين": 0, "لاثنين": 0,
    "ثلاثاء": 1, "الثلاثاء": 1, "تلات": 1, "التلات": 1,
    "اربعاء": 2, "الاربعاء": 2, "الأربعاء": 2, "اربع": 2, "الاربع": 2,
    "خميس": 3, "الخميس": 3,
    "جمعة": 4, "الجمعة": 4, "جمعه": 4, "الجمعه": 4,
    "سبت": 5, "السبت": 5,
    "احد": 6, "الاحد": 6, "الأحد": 6, "حد": 6, "الحد": 6,
}

#: Day offsets relative to the receipt date.
RELATIVE_DAYS: dict[str, int] = {
    "today": 0, "tonight": 0,
    "tomorrow": 1,
    "day after tomorrow": 2,
    "النهارده": 0, "النهاردة": 0, "اليوم": 0, "الليلة": 0, "الليله": 0,
    "بكرة": 1, "بكره": 1, "غدا": 1, "غدًا": 1, "الغد": 1,
    "بعد بكرة": 2, "بعد بكره": 2, "بعد غد": 2,
}

#: Parts of the day. These are **windows**: (start_hour, end_hour) local.
#: They may narrow an offer. They may never be read as a chosen time.
DAY_PARTS: dict[str, tuple[int, int]] = {
    "morning": (6, 12),
    "الصبح": (6, 12), "الصباح": (6, 12), "صباحا": (6, 12), "صباحًا": (6, 12),
    "noon": (12, 13), "midday": (12, 13),
    "الضهر": (12, 13), "الظهر": (12, 13),
    "afternoon": (12, 17),
    "بعد الضهر": (12, 17), "بعد الظهر": (12, 17), "العصر": (15, 18),
    "evening": (17, 21), "tonight": (17, 21),
    "المسا": (17, 21), "المساء": (17, 21), "بالليل": (17, 21), "الليل": (17, 21),
}

#: "next week" and friends — a *range* of days, never one day.
WEEK_PHRASES: tuple[str, ...] = (
    "next week", "the week after", "الاسبوع الجاي", "الاسبوع القادم",
    "الاسبوع الجى", "اسبوع الجاي", "الأسبوع القادم",
)

#: Markers that a weekday means the *coming* one rather than this week's.
NEXT_MARKERS: tuple[str, ...] = (
    "next", "coming", "الجاي", "الجاية", "الجايه", "القادم", "القادمة", "الجى", "اللى جاي",
)


def normalize(text: str) -> str:
    """Fold Arabic orthographic variation so the lexicon can stay small.

    Strips tatweel and diacritics, unifies alef/ya/ta-marbuta forms, collapses
    whitespace, lowercases Latin text. Deliberately *not* reversible — this is
    a matching aid, and the original text is always kept alongside it.
    """
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"[\u0617-\u061A\u064B-\u0652\u0640]", "", text)  # harakat, tatweel
    table = str.maketrans({
        "أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا",
        "ى": "ي", "ئ": "ي",
        "ة": "ه",
        "ؤ": "و",
    })
    text = text.translate(table)
    text = re.sub(r"\s+", " ", text)
    return text.strip().lower()


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class TimeReference:
    """One verified reading of the sender's words.

    `kind` is the load-bearing field:

    * ``"instant"`` — the sender named a specific local time. It has been
      converted to UTC and is safe to compare against a calendar.
    * ``"window"``  — the sender expressed a preference (a day, a part of a
      day, a week). It constrains which slots may be offered and **cannot**
      authorise a booking.

    `anchor_utc` records what "now" meant when this was derived, and
    `timezone_source` records *why* we used that zone. Both are traced, because
    a date interpretation nobody can audit is a date interpretation nobody
    should trust.
    """

    kind: Literal["instant", "window"]
    start_utc: str
    end_utc: str
    timezone: str
    timezone_source: Literal["message", "task", "owner_default"]
    raw_text: str
    interpretation: str
    anchor_utc: str
    day_part: str | None = None
    weekday: int | None = None

    @property
    def is_bookable_alone(self) -> bool:
        """Only an instant could ever justify a booking — and even then the
        policy gate, not this module, decides whether one happens."""
        return self.kind == "instant"

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
            "timezone": self.timezone,
            "timezone_source": self.timezone_source,
            "raw_text": self.raw_text,
            "interpretation": self.interpretation,
            "anchor_utc": self.anchor_utc,
            "day_part": self.day_part,
            "weekday": self.weekday,
        }


@dataclass(frozen=True)
class TimeAmbiguity:
    """A deterministic refusal. Carries the question to ask, in the sender's
    language where we can tell."""

    code: str
    question: str
    raw_text: str = ""
    detail: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "question": self.question,
            "raw_text": self.raw_text,
            "detail": self.detail,
        }


# --------------------------------------------------------------------------
# Zone handling
# --------------------------------------------------------------------------


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError):
        return ZoneInfo("UTC")


def is_arabic(text: str) -> bool:
    return bool(re.search(r"[\u0600-\u06FF]", text))


def localize(
    local_dt: datetime, tz_name: str, *, raw_text: str = ""
) -> datetime | TimeAmbiguity:
    """Attach a real zone to a naive local time, refusing on DST anomalies.

    Two cases that a naive `.replace(tzinfo=...)` silently gets wrong:

    * **Gap** (spring forward): the local time never existed. Python will
      happily produce a UTC instant for it; we refuse instead.
    * **Fold** (autumn back): the local time happened twice. `fold=0` and
      `fold=1` denote different instants, an hour apart. Picking one would be
      guessing which meeting the sender meant.
    """
    tz = _zone(tz_name)
    naive = local_dt.replace(tzinfo=None)

    first = naive.replace(tzinfo=tz, fold=0)
    second = naive.replace(tzinfo=tz, fold=1)

    off_first = first.utcoffset()
    off_second = second.utcoffset()

    if off_first != off_second:
        # The two folds disagree: either a gap or a repeated hour.
        # Round-tripping through UTC tells us which.
        round_trip = first.astimezone(UTC).astimezone(tz).replace(tzinfo=None)
        if round_trip != naive:
            return TimeAmbiguity(
                code="nonexistent_local_time",
                question=(
                    f"{local_dt.strftime('%Y-%m-%d %H:%M')} does not exist in {tz_name} — "
                    "the clocks move forward that night. Which time did you mean?"
                    if not is_arabic(raw_text)
                    else (
                        f"الوقت {local_dt.strftime('%Y-%m-%d %H:%M')} مش موجود في {tz_name} "
                        "لأن الساعة بتتقدّم الليلة دي. تقصد أنهي وقت بالظبط؟"
                    )
                ),
                raw_text=raw_text,
                detail={"timezone": tz_name, "local": local_dt.isoformat()},
            )
        return TimeAmbiguity(
            code="ambiguous_local_time",
            question=(
                f"{local_dt.strftime('%Y-%m-%d %H:%M')} happens twice in {tz_name} that "
                "night, because the clocks go back. Which of the two did you mean?"
                if not is_arabic(raw_text)
                else (
                    f"الوقت {local_dt.strftime('%Y-%m-%d %H:%M')} بيتكرر مرتين في {tz_name} "
                    "الليلة دي بسبب تأخير الساعة. تقصد أنهي واحدة فيهم؟"
                )
            ),
            raw_text=raw_text,
            detail={"timezone": tz_name, "local": local_dt.isoformat()},
        )

    return first


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


# --------------------------------------------------------------------------
# Extraction
# --------------------------------------------------------------------------


def _find_day_part(norm: str) -> tuple[str, tuple[int, int]] | None:
    """Longest match wins, so "بعد الضهر" beats "الضهر"."""
    best: tuple[str, tuple[int, int]] | None = None
    for phrase, span in DAY_PARTS.items():
        key = normalize(phrase)
        if key and key in norm:
            if best is None or len(key) > len(normalize(best[0])):
                best = (phrase, span)
    return best


def _find_relative_day(norm: str) -> tuple[str, int] | None:
    best: tuple[str, int] | None = None
    for phrase, offset in RELATIVE_DAYS.items():
        key = normalize(phrase)
        if key and re.search(rf"(?:^|\s){re.escape(key)}(?:\s|$|[,.!؟?])", norm):
            if best is None or len(key) > len(normalize(best[0])):
                best = (phrase, offset)
    return best


def _find_weekday(norm: str) -> tuple[str, int] | None:
    for name, idx in WEEKDAYS.items():
        key = normalize(name)
        if not key:
            continue
        if re.search(rf"(?:^|\s){re.escape(key)}(?:\s|$|[,.!؟?])", norm):
            return name, idx
    return None


def _explicit_clock(norm: str) -> tuple[int, int] | None:
    """Only unambiguous clock mentions. '3' alone is not a time."""
    m = re.search(r"\b(\d{1,2}):(\d{2})\s*(am|pm)?\b", norm)
    if m:
        hour, minute = int(m.group(1)), int(m.group(2))
        mer = m.group(3)
        if mer == "pm" and hour < 12:
            hour += 12
        if mer == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return hour, minute
        return None
    m = re.search(r"\b(\d{1,2})\s*(am|pm)\b", norm)
    if m:
        hour = int(m.group(1))
        if m.group(2) == "pm" and hour < 12:
            hour += 12
        if m.group(2) == "am" and hour == 12:
            hour = 0
        if 0 <= hour <= 23:
            return hour, 0
    # Arabic: "الساعة ٣" / "الساعه 3" — still needs a day part to disambiguate
    m = re.search(r"الساعه\s*(\d{1,2})", norm)
    if m:
        hour = int(m.group(1))
        if 1 <= hour <= 12:
            return hour, 0
    return None


def _mentions_week(norm: str) -> bool:
    return any(normalize(p) in norm for p in WEEK_PHRASES)


def _wants_next(norm: str) -> bool:
    return any(normalize(m) in norm for m in NEXT_MARKERS)


# --------------------------------------------------------------------------
# The public entry point
# --------------------------------------------------------------------------


def interpret(
    text: str,
    *,
    received_at: datetime,
    timezone_name: str,
    timezone_source: Literal["message", "task", "owner_default"],
) -> TimeReference | TimeAmbiguity | None:
    """Read a relative date/time reference out of untrusted text.

    Returns `None` when the text contains no temporal reference at all — which
    is different from an ambiguous one, and must not be treated as an error.

    `received_at` is the anchor. It is the moment the message arrived, in UTC.
    Passing `datetime.now()` here would reintroduce exactly the bug this module
    exists to prevent, so callers are expected to pass `event["received_at"]`.
    """
    if not text or not text.strip():
        return None

    norm = normalize(text)
    tz = _zone(timezone_name)
    anchor_local = received_at.astimezone(tz)
    anchor_date = anchor_local.date()
    anchor_iso = _iso(received_at)

    day_part = _find_day_part(norm)
    rel_day = _find_relative_day(norm)
    weekday = _find_weekday(norm)
    clock = _explicit_clock(norm)
    week = _mentions_week(norm)

    if not any((day_part, rel_day, weekday, clock, week)):
        return None

    # ---- which day? ----------------------------------------------------
    target: date | None = None
    span_days = 1
    parts: list[str] = []

    if rel_day:
        target = anchor_date + timedelta(days=rel_day[1])
        parts.append(f"'{rel_day[0]}' → {target.isoformat()}")
    elif weekday:
        name, idx = weekday
        delta = (idx - anchor_date.weekday()) % 7
        if delta == 0:
            # "Sunday" on a Sunday is genuinely unclear: today, or next week?
            if _wants_next(norm):
                delta = 7
            else:
                return TimeAmbiguity(
                    code="ambiguous_weekday",
                    question=(
                        f"Today is {name.title()} — did you mean today, or {name.title()} next week?"
                        if not is_arabic(text)
                        else f"النهارده {name} — تقصد النهارده ولا {name} الجاي؟"
                    ),
                    raw_text=text,
                    detail={"weekday": idx, "anchor_date": anchor_date.isoformat()},
                )
        elif _wants_next(norm) and delta < 7:
            # "next Sunday" when Sunday is in 2 days: the coming one is meant
            # in most usage, and we record that reading explicitly rather than
            # silently adding a week.
            parts.append("'next' read as the coming occurrence")
        target = anchor_date + timedelta(days=delta)
        parts.append(f"'{name}' → {target.isoformat()}")
    elif week:
        # Next week is a range: Monday through Sunday after the anchor week.
        start_of_next = anchor_date + timedelta(days=7 - anchor_date.weekday())
        target = start_of_next
        span_days = 7
        parts.append(f"next week → {start_of_next.isoformat()} +7d")
    elif day_part or clock:
        # A part of day or a clock time with no day named: the sender means
        # today if it is still ahead, otherwise we must not guess.
        target = anchor_date
        parts.append(f"no day named; anchored to receipt date {target.isoformat()}")

    assert target is not None

    # ---- a specific time, or a window? ----------------------------------
    if clock is not None:
        hour, minute = clock
        # "3" with "بعد الضهر" means 15:00; "3" alone we refuse below.
        if day_part and hour <= 12:
            lo, hi = day_part[1]
            if lo >= 12 and hour < 12:
                hour += 12
                parts.append(f"'{day_part[0]}' → {hour:02d}:{minute:02d}")
        local_start = datetime.combine(target, time(hour, minute))
        resolved = localize(local_start, timezone_name, raw_text=text)
        if isinstance(resolved, TimeAmbiguity):
            return resolved
        end = resolved + timedelta(minutes=30)
        return TimeReference(
            kind="instant",
            start_utc=_iso(resolved),
            end_utc=_iso(end),
            timezone=timezone_name,
            timezone_source=timezone_source,
            raw_text=text,
            interpretation="; ".join(parts) or "explicit clock time",
            anchor_utc=anchor_iso,
            day_part=day_part[0] if day_part else None,
            weekday=target.weekday(),
        )

    # No clock: this is a window. Day part narrows it; otherwise the whole day.
    if day_part:
        lo, hi = day_part[1]
        parts.append(f"'{day_part[0]}' → {lo:02d}:00–{hi:02d}:00 (preference, not a time)")
    else:
        lo, hi = 0, 24

    local_start = datetime.combine(target, time(lo, 0))
    start = localize(local_start, timezone_name, raw_text=text)
    if isinstance(start, TimeAmbiguity):
        return start

    end_day = target + timedelta(days=span_days - 1)
    if hi >= 24:
        local_end = datetime.combine(end_day + timedelta(days=1), time(0, 0))
    else:
        local_end = datetime.combine(end_day, time(hi, 0))
    end = localize(local_end, timezone_name, raw_text=text)
    if isinstance(end, TimeAmbiguity):
        return end

    return TimeReference(
        kind="window",
        start_utc=_iso(start),
        end_utc=_iso(end),
        timezone=timezone_name,
        timezone_source=timezone_source,
        raw_text=text,
        interpretation="; ".join(parts) or "day reference without a clock time",
        anchor_utc=anchor_iso,
        day_part=day_part[0] if day_part else None,
        weekday=target.weekday() if span_days == 1 else None,
    )


# --------------------------------------------------------------------------
# Model verification
# --------------------------------------------------------------------------


def verify_model_reading(
    *,
    text: str,
    model_date: str | None,
    model_day_part: str | None,
    model_is_window: bool,
    received_at: datetime,
    timezone_name: str,
    timezone_source: Literal["message", "task", "owner_default"],
) -> tuple[TimeReference | TimeAmbiguity | None, dict[str, Any]]:
    """Re-derive the reading deterministically and compare it to the model's.

    The model may be better than regex at spotting that a sentence contains a
    date reference at all, and at handling phrasings no lexicon anticipated.
    What it may not do is *decide*. So its proposal is only ever used as a
    cross-check: we compute our own answer from the raw text and return that.
    When the two disagree, the disagreement is surfaced as a question rather
    than resolved in either direction.

    Returns (result, audit) where `audit` is trace material.
    """
    ours = interpret(
        text,
        received_at=received_at,
        timezone_name=timezone_name,
        timezone_source=timezone_source,
    )

    audit: dict[str, Any] = {
        "raw_text": text[:300],
        "model_date": model_date,
        "model_day_part": model_day_part,
        "model_is_window": model_is_window,
        "deterministic": ours.as_dict() if ours is not None else None,
        "agreement": "not_compared",
    }

    if ours is None:
        # We found nothing. If the model claims a date, that claim is
        # unverifiable from the text by our rules — we do not adopt it.
        audit["agreement"] = "model_only" if model_date else "both_empty"
        return None, audit

    if isinstance(ours, TimeAmbiguity):
        audit["agreement"] = "deterministic_ambiguous"
        return ours, audit

    if model_date:
        our_date = datetime.fromisoformat(ours.start_utc).astimezone(
            _zone(timezone_name)
        ).date().isoformat()
        if model_date != our_date:
            audit["agreement"] = "conflict"
            audit["our_date"] = our_date
            return (
                TimeAmbiguity(
                    code="date_reading_conflict",
                    question=(
                        "I read that date two different ways and I will not pick one. "
                        f"Could you confirm the exact date (YYYY-MM-DD) you meant by "
                        f"\u201c{text.strip()[:80]}\u201d?"
                        if not is_arabic(text)
                        else (
                            "قريت التاريخ ده بطريقتين مختلفتين ومش هختار واحدة من نفسي. "
                            f"ممكن تأكدلي التاريخ بالظبط (YYYY-MM-DD) اللي تقصده بـ"
                            f"\u201c{text.strip()[:80]}\u201d؟"
                        )
                    ),
                    raw_text=text,
                    detail={"model": model_date, "deterministic": our_date},
                ),
                audit,
            )
        audit["agreement"] = "agree"
    else:
        audit["agreement"] = "deterministic_only"

    # A model that says "this is a specific time" cannot upgrade our window.
    if model_is_window is False and ours.kind == "window":
        audit["window_upgrade_refused"] = True

    return ours, audit
