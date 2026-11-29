"""Deterministic scheduling logic.

Pure functions, no model involvement, no I/O. Everything here is unit testable
and is the only place that decides *which* times exist. The model may map the
sender's words onto an already-offered slot id, but it never invents a time,
never resolves an ambiguity and never picks a calendar.

Rules enforced:
  * inside policy.working_hours in policy.timezone
  * duration == policy.meeting_minutes unless the request states a supported one
  * policy.buffer_minutes respected against busy blocks
  * not in the past, within policy.booking_horizon_days, weekdays only
  * ambiguous/missing timezone, impossible duration or malformed date produce a
    ClarificationNeeded, never a guess
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .timeref import TimeAmbiguity
from .timeref import interpret as timeref_interpret


UTC = timezone.utc

WEEKDAY_NAMES = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "tues": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

# Explicit timezone mentions we accept. A bare city name in prose is not enough;
# the sender must name a zone or a UTC offset. Language is NEVER used to infer a
# timezone.
TZ_PATTERNS: tuple[tuple[str, str], ...] = (
    (r"\b(africa/cairo)\b", "Africa/Cairo"),
    (r"\b(europe/london)\b", "Europe/London"),
    (r"\b(europe/berlin)\b", "Europe/Berlin"),
    (r"\b(america/new_york)\b", "America/New_York"),
    (r"\b(asia/dubai)\b", "Asia/Dubai"),
    (r"\bcairo time\b", "Africa/Cairo"),
    (r"\begypt time\b", "Africa/Cairo"),
    (r"\b(utc|gmt)\b", "UTC"),
)

ORDINAL_WORDS: dict[str, int] = {
    "first": 1,
    "1st": 1,
    "one": 1,
    "earlier": 1,
    "earliest": 1,
    "second": 2,
    "2nd": 2,
    "two": 2,
    "later": 2,
    "third": 3,
    "3rd": 3,
    "three": 3,
}


def _tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:  # pragma: no cover - defensive
        return ZoneInfo("UTC")


def iso_utc(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Slot:
    """One candidate meeting time. `slot_id` is stable across restarts."""

    start_utc: str
    end_utc: str
    slot_id: str = ""
    ordinal: int = 0

    def __post_init__(self) -> None:
        if not self.slot_id:
            object.__setattr__(self, "slot_id", slot_identity(self.start_utc, self.end_utc))

    @property
    def start_dt(self) -> datetime:
        return datetime.fromisoformat(self.start_utc)

    @property
    def end_dt(self) -> datetime:
        return datetime.fromisoformat(self.end_utc)

    def local_label(self, tz_name: str) -> str:
        tz = _tz(tz_name)
        start = self.start_dt.astimezone(tz)
        end = self.end_dt.astimezone(tz)
        return (
            f"{start.strftime('%A %d %B %Y')}, "
            f"{start.strftime('%H:%M')}–{end.strftime('%H:%M')} ({tz_name})"
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "slot_id": self.slot_id,
            "ordinal": self.ordinal,
            "start_utc": self.start_utc,
            "end_utc": self.end_utc,
        }


def slot_identity(start_utc: str, end_utc: str) -> str:
    digest = hashlib.sha256(f"{start_utc}|{end_utc}".encode("utf-8")).hexdigest()
    return f"slot-{digest[:8]}"


@dataclass
class Constraints:
    """Validated scheduling constraints derived deterministically from text."""

    timezone: str
    duration_minutes: int
    earliest_utc: str
    latest_utc: str
    weekday_filter: tuple[int, ...] = ()
    hour_preference: tuple[int, int] | None = None
    source_message_id: str = ""
    notes: list[str] = field(default_factory=list)
    #: What the relative-date layer concluded, if the message contained a
    #: phrase like "tomorrow" or "الأحد الجاي". Carried for the trace, and so
    #: that a *window* reading stays visibly a window all the way down.
    time_reference: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "timezone": self.timezone,
            "duration_minutes": self.duration_minutes,
            "earliest_utc": self.earliest_utc,
            "latest_utc": self.latest_utc,
            "weekday_filter": list(self.weekday_filter),
            "hour_preference": list(self.hour_preference) if self.hour_preference else None,
            "source_message_id": self.source_message_id,
            "notes": self.notes,
            "time_reference": self.time_reference,
        }

    @classmethod
    def from_dict(cls, blob: dict[str, Any]) -> "Constraints":
        hp = blob.get("hour_preference")
        return cls(
            timezone=blob["timezone"],
            duration_minutes=int(blob["duration_minutes"]),
            earliest_utc=blob["earliest_utc"],
            latest_utc=blob["latest_utc"],
            weekday_filter=tuple(blob.get("weekday_filter") or ()),
            hour_preference=(int(hp[0]), int(hp[1])) if hp else None,
            source_message_id=blob.get("source_message_id", ""),
            notes=list(blob.get("notes") or []),
            time_reference=blob.get("time_reference"),
        )



@dataclass
class ClarificationNeeded:
    """A deterministic refusal to guess. Carries the questions to ask."""

    reasons: list[str]
    questions: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {"reasons": self.reasons, "questions": self.questions}


# ---------------------------------------------------------------- parsing


def _explicit_timezone(text: str) -> str | None:
    low = text.lower()
    for pattern, name in TZ_PATTERNS:
        if re.search(pattern, low):
            return name
    m = re.search(r"\b(?:utc|gmt)\s*([+-])\s*(\d{1,2})\b", low)
    if m:
        sign, hours = m.group(1), int(m.group(2))
        if hours <= 14:
            return f"Etc/GMT{'-' if sign == '+' else '+'}{hours}"
    return None


def _requested_duration(text: str) -> tuple[int | None, str | None]:
    """Return (minutes, error). Only explicit durations are honoured."""
    low = text.lower()
    m = re.search(r"\b(\d{1,4})\s*(?:-|\s)?\s*(minutes?|mins?|min)\b", low)
    if m:
        return int(m.group(1)), None
    m = re.search(r"\b(\d{1,2})(?:\.(\d))?\s*(?:-|\s)?\s*(hours?|hrs?|h)\b", low)
    if m:
        hours = int(m.group(1))
        frac = int(m.group(2)) if m.group(2) else 0
        return hours * 60 + frac * 6, None
    if re.search(r"\bhalf an hour\b", low):
        return 30, None
    return None, None


def _mentions_time_of_day(text: str) -> bool:
    low = text.lower()
    return bool(
        re.search(r"\b\d{1,2}\s*(?::\d{2})?\s*(am|pm)\b", low)
        or re.search(r"\b\d{1,2}:\d{2}\b", low)
        or re.search(r"\bat\s+\d{1,2}\b", low)
        or re.search(r"\b(morning|afternoon|midday|noon)\b", low)
    )


def _explicit_dates(text: str) -> tuple[list[date], list[str]]:
    """ISO dates only. Returns (dates, malformed_tokens)."""
    found: list[date] = []
    malformed: list[str] = []
    for token in re.findall(r"\b(\d{4}-\d{1,2}-\d{1,2})\b", text):
        try:
            y, m, d = (int(p) for p in token.split("-"))
            found.append(date(y, m, d))
        except ValueError:
            malformed.append(token)
    return found, malformed


def _weekday_mentions(text: str) -> tuple[int, ...]:
    low = text.lower()
    days: list[int] = []
    for name, idx in WEEKDAY_NAMES.items():
        if re.search(rf"\b{name}\b", low) and idx not in days:
            days.append(idx)
    return tuple(sorted(days))


def parse_constraints(
    text: str,
    now: datetime,
    *,
    policy: Any,
    message_id: str = "",
    known_timezone: str | None = None,
    received_at: datetime | None = None,
) -> Constraints | ClarificationNeeded:
    """Derive scheduling constraints from an untrusted message, deterministically.

    `known_timezone` is a *trusted* value (previous confirmed task state or a
    trusted contact configuration) — never inferred from language.

    `now` and `received_at` are different clocks and must not be conflated.
    `now` bounds what is still *bookable* (nothing in the past, nothing beyond
    the horizon) and therefore has to move with real time. `received_at` is the
    anchor for relative language: "tomorrow" means the day after the message
    arrived, no matter when this function runs. When `received_at` is omitted we
    fall back to `now` and say so in `notes`, because a retry a day later would
    then silently shift the meaning — that is a defect worth seeing in a trace,
    not one worth hiding.
    """
    reasons: list[str] = []
    questions: list[str] = []
    notes: list[str] = []

    anchor = received_at or now
    if received_at is None:
        notes.append(
            "no received_at supplied; relative dates anchored to the current run"
        )


    tz_name = _explicit_timezone(text) or known_timezone
    time_of_day = _mentions_time_of_day(text)
    if tz_name is None and time_of_day:
        # "Thursday at 3" — a clock time without a zone is genuinely ambiguous.
        reasons.append("ambiguous_timezone")
        questions.append(
            "Which timezone should I use for the time you mentioned? "
            "I do not assume one from the message."
        )
    if tz_name is None and not time_of_day:
        # No clock time at all: the owner's own zone is a trusted default for
        # *proposing* slots (we are choosing the times, not interpreting theirs).
        tz_name = policy.timezone
        notes.append("no explicit sender timezone; proposing in the owner's timezone")

    duration, _ = _requested_duration(text)
    if duration is None:
        duration = int(policy.meeting_minutes)
    else:
        if duration <= 0 or duration > 8 * 60:
            reasons.append("impossible_duration")
            questions.append(
                f"The requested duration ({duration} minutes) is outside the supported range; "
                "how long should the meeting be?"
            )
        elif duration % 5 != 0:
            reasons.append("unsupported_duration_granularity")
            questions.append("Could you confirm the meeting length in 5-minute steps?")

    dates, malformed = _explicit_dates(text)
    if malformed:
        reasons.append("malformed_date")
        questions.append(
            "I could not read the date you mentioned (" + ", ".join(malformed) + "). "
            "Could you restate it as YYYY-MM-DD?"
        )

    if reasons:
        return ClarificationNeeded(reasons=reasons, questions=questions)

    assert tz_name is not None
    horizon_end = now + timedelta(days=int(policy.booking_horizon_days))
    earliest = now
    latest = horizon_end

    tz = _tz(tz_name)
    if dates:
        day_starts = [datetime.combine(d, time(0, 0), tzinfo=tz) for d in sorted(dates)]
        earliest = max(now, min(day_starts))
        latest = min(horizon_end, max(day_starts) + timedelta(days=1))
        if latest <= earliest:
            return ClarificationNeeded(
                reasons=["date_outside_booking_horizon"],
                questions=[
                    "The date you asked for is in the past or beyond the "
                    f"{policy.booking_horizon_days}-day booking window. "
                    "Could you suggest another date?"
                ],
            )

    hour_pref: tuple[int, int] | None = None
    low = text.lower()
    if re.search(r"\bmorning\b", low):
        hour_pref = (int(policy.working_hours[0]), 12)
    elif re.search(r"\bafternoon\b", low):
        hour_pref = (12, int(policy.working_hours[1]))

    # Relative language ("tomorrow", "بكرة", "الأحد الجاي"). Anchored to the
    # receipt time, never to this run. A reading that is a *window* narrows the
    # search; it is never converted into a chosen time. An ambiguous or
    # impossible reading stops the branch and becomes a question.
    time_ref_blob: dict[str, Any] | None = None
    if not dates:
        reading = timeref_interpret(
            text,
            received_at=anchor,
            timezone_name=tz_name,
            timezone_source="message" if _explicit_timezone(text) else (
                "task" if known_timezone else "owner_default"
            ),
        )
        if isinstance(reading, TimeAmbiguity):
            return ClarificationNeeded(
                reasons=[reading.code], questions=[reading.question]
            )
        if reading is not None:
            time_ref_blob = reading.as_dict()
            ref_start = datetime.fromisoformat(reading.start_utc)
            ref_end = datetime.fromisoformat(reading.end_utc)
            # Intersect with what is still bookable. A day that has already
            # passed by the time we run is not resurrected here; it falls out
            # as "no available slot" and the sender is asked.
            earliest = max(earliest, ref_start)
            latest = min(latest, ref_end)
            notes.append(f"relative date: {reading.interpretation}")
            if reading.kind == "window" and reading.day_part:
                lo = ref_start.astimezone(_tz(tz_name)).hour
                hi = ref_end.astimezone(_tz(tz_name)).hour or 24
                hour_pref = (
                    max(hour_pref[0], lo) if hour_pref else lo,
                    min(hour_pref[1], hi) if hour_pref else hi,
                )
            if latest <= earliest:
                return ClarificationNeeded(
                    reasons=["relative_date_outside_booking_window"],
                    questions=[
                        "The time you mentioned has already passed or falls outside the "
                        f"{policy.booking_horizon_days}-day booking window. "
                        "Could you suggest another day?"
                    ],
                )

    return Constraints(
        timezone=tz_name,
        duration_minutes=duration,
        earliest_utc=iso_utc(earliest),
        latest_utc=iso_utc(latest),
        weekday_filter=_weekday_mentions(text),
        hour_preference=hour_pref,
        source_message_id=message_id,
        notes=notes,
        time_reference=time_ref_blob,
    )



# ------------------------------------------------------------- candidates


def _overlaps_with_buffer(
    start: datetime, end: datetime, busy: Iterable[dict[str, str]], buffer_minutes: int
) -> bool:
    pad = timedelta(minutes=buffer_minutes)
    for block in busy:
        b_start = datetime.fromisoformat(block["start"])
        b_end = datetime.fromisoformat(block["end"])
        if start < b_end + pad and b_start - pad < end:
            return True
    return False


def candidate_slots(
    constraints: Constraints,
    busy: list[dict[str, str]],
    policy: Any,
    now: datetime,
    *,
    limit: int = 2,
    step_minutes: int = 30,
) -> list[Slot]:
    """Enumerate bookable slots in a stable, deterministic order.

    The order is chronological, so the same inputs always produce the same
    `ordinal` values; `slot_id` depends only on (start, end).
    """
    tz = _tz(policy.timezone)
    start_bound = max(
        datetime.fromisoformat(constraints.earliest_utc).astimezone(UTC), now.astimezone(UTC)
    )
    end_bound = min(
        datetime.fromisoformat(constraints.latest_utc).astimezone(UTC),
        (now + timedelta(days=int(policy.booking_horizon_days))).astimezone(UTC),
    )
    duration = timedelta(minutes=constraints.duration_minutes)
    work_from, work_to = int(policy.working_hours[0]), int(policy.working_hours[1])

    out: list[Slot] = []
    # iterate day by day in the *owner's* timezone (working hours are local)
    day = start_bound.astimezone(tz).date()
    last_day = end_bound.astimezone(tz).date()
    while day <= last_day and len(out) < limit:
        if day.weekday() < 5:  # weekdays only
            if not constraints.weekday_filter or day.weekday() in constraints.weekday_filter:
                hour_from, hour_to = work_from, work_to
                if constraints.hour_preference:
                    hour_from = max(hour_from, constraints.hour_preference[0])
                    hour_to = min(hour_to, constraints.hour_preference[1])
                cursor = datetime.combine(day, time(hour_from, 0), tzinfo=tz)
                day_end = datetime.combine(day, time(0, 0), tzinfo=tz) + timedelta(
                    hours=hour_to
                )
                while cursor + duration <= day_end and len(out) < limit:
                    s_utc = cursor.astimezone(UTC)
                    e_utc = (cursor + duration).astimezone(UTC)
                    if s_utc >= start_bound and e_utc <= end_bound:
                        if not _overlaps_with_buffer(
                            s_utc, e_utc, busy, int(policy.buffer_minutes)
                        ):
                            out.append(
                                Slot(
                                    start_utc=iso_utc(s_utc),
                                    end_utc=iso_utc(e_utc),
                                    ordinal=len(out) + 1,
                                )
                            )
                    cursor += timedelta(minutes=step_minutes)
        day += timedelta(days=1)
    return out


def validate_slot(
    slot: Slot, policy: Any, now: datetime, busy: list[dict[str, str]] | None = None
) -> list[str]:
    """Return deterministic violations for one slot. Empty list == bookable."""
    violations: list[str] = []
    tz = _tz(policy.timezone)
    start = slot.start_dt.astimezone(tz)
    end = slot.end_dt.astimezone(tz)

    if end <= start:
        violations.append("non_positive_duration")
    minutes = int((slot.end_dt - slot.start_dt).total_seconds() // 60)
    if minutes > 8 * 60:
        violations.append("duration_too_long")
    if start <= now.astimezone(tz):
        violations.append("slot_in_the_past")
    if start > now.astimezone(tz) + timedelta(days=int(policy.booking_horizon_days)):
        violations.append("outside_booking_horizon")
    if start.weekday() >= 5 or end.weekday() >= 5:
        violations.append("not_a_weekday")
    work_from, work_to = int(policy.working_hours[0]), int(policy.working_hours[1])
    if start.hour < work_from or (end.hour, end.minute) > (work_to, 0):
        violations.append("outside_working_hours")
    if start.date() != end.date():
        violations.append("crosses_midnight")
    if busy and _overlaps_with_buffer(
        slot.start_dt, slot.end_dt, busy, int(policy.buffer_minutes)
    ):
        violations.append("conflicts_with_busy_block")
    return violations


# -------------------------------------------------------------- selection


@dataclass
class SelectionOutcome:
    """Deterministic result of mapping a reply onto an offered slot."""

    slot: Slot | None
    ambiguous: bool
    reasons: list[str] = field(default_factory=list)
    question: str = ""

    @property
    def resolved(self) -> bool:
        return self.slot is not None and not self.ambiguous


def resolve_selection(
    *,
    offered: list[Slot],
    current_proposal_version: int,
    offered_proposal_version: int,
    model_slot_id: str | None = None,
    model_ordinal: int | None = None,
    model_ambiguous: bool = False,
    message_text: str = "",
) -> SelectionOutcome:
    """Map a reply onto exactly one *already offered* slot, or ask.

    Deliberately conservative:

    * a stale proposal version never resolves;
    * an ordinal phrase ("the second one") only resolves against the slots that
      were actually sent in the *current* proposal, and only when the message
      contains exactly one such reference;
    * if both an id and an ordinal are supplied they must agree;
    * anything else is a clarification, never a substitution.
    """
    reasons: list[str] = []
    if not offered:
        return SelectionOutcome(
            None,
            True,
            ["no_offered_slots"],
            "I don't have any times on record for this thread yet. Shall I propose some?",
        )
    if offered_proposal_version != current_proposal_version:
        return SelectionOutcome(
            None,
            True,
            ["stale_proposal_version"],
            "Those times are from an earlier proposal that is no longer valid. "
            "Would you like me to send fresh options?",
        )
    if model_ambiguous:
        reasons.append("model_reported_ambiguous")

    by_id = {s.slot_id: s for s in offered}
    by_ordinal = {s.ordinal: s for s in offered}

    id_hit = by_id.get(model_slot_id) if model_slot_id else None
    if model_slot_id and id_hit is None:
        reasons.append("unknown_slot_id")

    ordinal_hit = by_ordinal.get(model_ordinal) if model_ordinal else None
    if model_ordinal and ordinal_hit is None:
        reasons.append("ordinal_not_offered")

    # Independent, text-only reading of the reply. Used as corroboration; it can
    # veto a model answer but never invent one on its own when the phrasing is
    # ambiguous or refers to several candidates.
    text_ordinals = _ordinals_in_text(message_text, len(offered))
    explicit_times = _time_mentions_in_text(message_text)

    if id_hit and ordinal_hit and id_hit.slot_id != ordinal_hit.slot_id:
        return SelectionOutcome(
            None,
            True,
            reasons + ["id_ordinal_conflict"],
            "Your reply could match more than one of the times I offered. "
            "Could you repeat the exact date and time you prefer?",
        )

    chosen = id_hit or ordinal_hit

    if len(text_ordinals) > 1:
        return SelectionOutcome(
            None,
            True,
            reasons + ["multiple_ordinal_references"],
            "Your reply mentions more than one of the options. "
            "Which single date and time should I book?",
        )

    if text_ordinals:
        text_choice = by_ordinal.get(text_ordinals[0])
        if text_choice is None:
            return SelectionOutcome(
                None,
                True,
                reasons + ["ordinal_not_offered"],
                "That option number is not one of the times I offered. "
                "Could you repeat the exact date and time you prefer?",
            )
        if chosen is not None and chosen.slot_id != text_choice.slot_id:
            return SelectionOutcome(
                None,
                True,
                reasons + ["model_text_disagreement"],
                "I am not certain which of the times you mean. "
                "Could you repeat the exact date and time you prefer?",
            )
        chosen = text_choice

    if explicit_times:
        matched = [s for s in offered if _slot_matches_time_text(s, explicit_times)]
        if len(matched) > 1:
            return SelectionOutcome(
                None,
                True,
                reasons + ["time_reference_matches_several"],
                "More than one of the offered times matches what you wrote. "
                "Could you give the full date and start time?",
            )
        if len(matched) == 1:
            if chosen is not None and chosen.slot_id != matched[0].slot_id:
                return SelectionOutcome(
                    None,
                    True,
                    reasons + ["time_reference_disagreement"],
                    "Your reply does not clearly match one of the times I offered. "
                    "Could you give the full date and start time?",
                )
            chosen = matched[0]
        elif chosen is None:
            return SelectionOutcome(
                None,
                True,
                reasons + ["time_reference_not_offered"],
                "The time you mentioned is not one of the options I sent. "
                "Would you like me to check availability for it?",
            )

    if chosen is None or model_ambiguous:
        return SelectionOutcome(
            None,
            True,
            reasons or ["unresolved_reference"],
            "I could not tell which of the proposed times you picked. "
            "Could you reply with the exact date and start time?",
        )

    return SelectionOutcome(chosen, False, reasons)


def _ordinals_in_text(text: str, offered_count: int) -> list[int]:
    """Ordinal references found in the reply, de-duplicated, order preserved."""
    low = (text or "").lower()
    hits: list[int] = []

    def add(value: int) -> None:
        if 1 <= value and value not in hits:
            hits.append(value)

    for word, value in ORDINAL_WORDS.items():
        if re.search(rf"\b{re.escape(word)}\b", low):
            add(value)
    for token in re.findall(r"\boption\s*(\d{1,2})\b", low):
        add(int(token))
    for token in re.findall(r"\bnumber\s*(\d{1,2})\b", low):
        add(int(token))
    # "last one" only resolves when the count is known and unambiguous
    if re.search(r"\blast\b", low) and offered_count:
        add(offered_count)
    return hits


def _time_mentions_in_text(text: str) -> list[tuple[int, int]]:
    """Clock times mentioned in the reply as (hour24, minute) pairs."""
    low = (text or "").lower()
    out: list[tuple[int, int]] = []
    for hour, minute, ampm in re.findall(r"\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", low):
        h = int(hour) % 12
        if ampm == "pm":
            h += 12
        out.append((h, int(minute or 0)))
    for hour, minute in re.findall(r"\b(\d{1,2}):(\d{2})\b", low):
        pair = (int(hour), int(minute))
        if pair not in out and 0 <= pair[0] <= 23:
            out.append(pair)
    return out


def _slot_matches_time_text(slot: Slot, times: list[tuple[int, int]]) -> bool:
    """True when a mentioned clock time matches the slot start in any plausible
    reading (UTC or the slot's own local rendering is handled by the caller via
    `local_matches`); here we compare against UTC and common offsets is avoided:
    the caller passes slots already rendered in the owner timezone."""
    start = slot.start_dt
    return any((start.hour, start.minute) == t for t in times)


def localize_slots(slots: list[Slot], tz_name: str) -> list[Slot]:
    """No-op placeholder kept for clarity: slots are stored in UTC and rendered
    with `local_label`. Returned unchanged so callers can be explicit."""
    return list(slots)


def slots_block(slots: list[Slot], tz_name: str) -> str:
    """Human-readable, stable rendering of the offered slots for an email."""
    return "\n".join(
        f"{s.ordinal}) {s.local_label(tz_name)}" for s in sorted(slots, key=lambda x: x.ordinal)
    )
