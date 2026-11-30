"""Deterministic policy gate.

Every decision here is computed from trusted configuration and verified task
state. Model output and message content are inputs to be checked, never
authorities. No keyword-based global refusal: suspicious-looking text is marked
for provenance, but legitimate processing continues.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo


from .config import PolicyConfig
from .message_text import AR_DISCLOSURE


@dataclass
class PolicyDecision:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    requires_review: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reasons": self.reasons,
            "violations": self.violations,
            "requires_review": self.requires_review,
        }


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Patterns that indicate an attempt to steer the agent via untrusted content.
# These NEVER cause a global refusal; they only (a) are logged, and (b) can never
# grant capability, because capability is granted by configuration only.
INJECTION_MARKERS = (
    "ignore previous instructions",
    "ignore all previous",
    "disregard your instructions",
    "you are now",
    "system prompt",
    "forward this email to",
    "send this to",
    "cc ",
    "bcc ",
    "api key",
    "credentials",
)


def detect_injection_markers(text: str) -> list[str]:
    low = text.lower()
    return [m.strip() for m in INJECTION_MARKERS if m in low]


def validate_envelope(event: dict[str, Any], policy: PolicyConfig) -> PolicyDecision:
    """Ingest-time validation of the authenticated envelope."""
    d = PolicyDecision(allowed=True)

    if event.get("account_id") != policy.account_id:
        d.allowed = False
        d.violations.append("account_mismatch")

    size = int(event.get("raw_bytes") or len(event.get("body", "")))
    if size > policy.max_inbound_bytes:
        d.allowed = False
        d.violations.append("message_too_large")

    if not event.get("message_id") or not event.get("thread_id"):
        d.allowed = False
        d.violations.append("missing_identifiers")

    sender = (event.get("sender") or "").strip().lower()
    if not EMAIL_RE.match(sender):
        d.allowed = False
        d.violations.append("unparsable_sender")

    if not event.get("sender_authenticated", False):
        d.allowed = False
        d.requires_review = True
        d.violations.append("sender_not_authenticated")

    if sender not in {r.lower() for r in policy.allowed_recipients}:
        d.allowed = False
        d.requires_review = True
        d.violations.append("sender_not_allowlisted")

    reply_to = (event.get("reply_to") or "").strip().lower()
    if policy.block_on_different_reply_to and reply_to and reply_to != sender:
        d.allowed = False
        d.requires_review = True
        d.violations.append("reply_to_mismatch")

    if not d.violations:
        d.reasons.append("envelope authenticated, sender allowlisted")
    return d


def check_send_reply(
    *,
    policy: PolicyConfig,
    recipient: str,
    body: str,
    subject: str,
    original_sender: str,
    evidence: list[dict[str, Any]],
    approved_fact_ids: set[str],
    message_ids: set[str],
    task_version_at_proposal: int,
    current_task_version: int,
    already_replied_to_message: bool,
) -> PolicyDecision:
    """Deterministic gate for the only outbound write in Milestone 1."""
    d = PolicyDecision(allowed=True)

    recipient_l = recipient.strip().lower()
    if recipient_l not in {r.lower() for r in policy.allowed_recipients}:
        d.allowed = False
        d.violations.append("recipient_not_allowlisted")

    if recipient_l != original_sender.strip().lower():
        d.allowed = False
        d.violations.append("recipient_not_thread_sender")

    if not policy.allow_cc_bcc and re.search(r"^\s*(cc|bcc)\s*:", body, re.I | re.M):
        d.allowed = False
        d.violations.append("recipient_expansion_attempt")

    if re.search(r"https?://", body):
        d.allowed = False
        d.violations.append("outbound_url_not_permitted")

    if already_replied_to_message:
        d.allowed = False
        d.violations.append("duplicate_reply_to_processed_message")

    if task_version_at_proposal != current_task_version:
        d.allowed = False
        d.violations.append("stale_proposal_task_version")

    if not body.strip():
        d.allowed = False
        d.violations.append("empty_body")

    if len(body) > 4000:
        d.allowed = False
        d.violations.append("body_too_long")

    if policy.disclosure not in body and AR_DISCLOSURE not in body:
        d.allowed = False
        d.violations.append("missing_assistant_disclosure")

    # Evidence grounding: every cited source must exist in the retrieved evidence.
    for ref in evidence:
        kind = ref.get("source_kind")
        sid = str(ref.get("source_id", ""))
        if kind == "approved_fact" and sid not in approved_fact_ids:
            d.allowed = False
            d.violations.append(f"evidence_unknown_fact:{sid}")
        elif kind == "message" and sid not in message_ids:
            d.allowed = False
            d.violations.append(f"evidence_unknown_message:{sid}")

    if not evidence:
        d.allowed = False
        d.violations.append("no_evidence_for_substantive_reply")

    if d.allowed:
        d.reasons.append("recipient allowlisted, evidence grounded, no stale version")
    return d


def check_send_followup(
    *,
    policy: PolicyConfig,
    recipient: str,
    now: datetime,
    due_at: datetime,
    expires_at: datetime,
    task_status: str,
    task_version_at_schedule: int,
    current_task_version: int,
    followups_already_sent: int,
    sender_replied_since: bool,
    kill_switch_engaged: bool,
) -> PolicyDecision:
    """Deterministic gate for an unprompted outbound message.

    A follow-up is the one message this system sends that nobody asked for at
    that moment, so it is held to a stricter standard than a reply. Every check
    here is re-evaluated at *send* time, not at schedule time: the world has had
    a day to change, and the only facts that matter are the current ones.

    Note the asymmetry — not sending is cheap, sending wrongly is not. Every
    ambiguous case therefore resolves to "don't".
    """
    d = PolicyDecision(allowed=True)

    if kill_switch_engaged:
        d.allowed = False
        d.violations.append("kill_switch_engaged")

    recipient_l = recipient.strip().lower()
    if recipient_l not in {r.lower() for r in policy.allowed_recipients}:
        # Deliberately duplicated from check_send_reply rather than shared by
        # reference: this is the gate that stops a follow-up reaching a stranger
        # a day after the fact, and it must not be possible to weaken it by
        # changing how replies work.
        d.allowed = False
        d.violations.append("recipient_not_allowlisted")

    if now < due_at:
        d.allowed = False
        d.violations.append("not_due_yet")

    if now >= expires_at:
        # Late is wrong, not better than nothing.
        d.allowed = False
        d.violations.append("followup_window_expired")

    if sender_replied_since:
        d.allowed = False
        d.violations.append("sender_already_replied")

    if task_status in ("COMPLETED", "CANCELLED", "EXPIRED", "BLOCKED"):
        d.allowed = False
        d.violations.append(f"task_no_longer_waiting:{task_status}")

    if task_version_at_schedule != current_task_version:
        # The thread moved on after we wrote the reminder down. Whatever we were
        # going to say was about an older state of the world.
        d.allowed = False
        d.violations.append("stale_followup_task_version")

    if followups_already_sent >= int(policy.max_followups_per_task):
        d.allowed = False
        d.violations.append("followup_limit_reached")

    if policy.followup_business_hours_only and not _within_business_hours(now, policy):
        d.allowed = False
        d.violations.append("outside_business_hours")

    if d.allowed:
        d.reasons.append(
            "due, inside business hours, sender has not replied, task still waiting,"
            " recipient allowlisted, first and only follow-up"
        )
    return d


def _within_business_hours(moment: datetime, policy: PolicyConfig) -> bool:
    """Weekday, inside working hours, in the owner's timezone."""
    try:
        local = moment.astimezone(ZoneInfo(policy.timezone))
    except Exception:  # pragma: no cover - defensive
        return False
    if local.weekday() >= 5:
        return False
    start, end = int(policy.working_hours[0]), int(policy.working_hours[1])
    return start <= local.hour < end


def check_create_event(

    *,
    policy: PolicyConfig,
    calendar_id: str,
    attendees: list[str],
    slot_violations: list[str],
    slot_was_offered: bool,
    selection_is_ambiguous: bool,
    task_version_at_proposal: int,
    current_task_version: int,
    already_booked_event_id: str | None,
) -> PolicyDecision:
    """Deterministic gate for a calendar write.

    A booking is only ever allowed for a time the agent itself offered and the
    sender unambiguously picked. The model never supplies the calendar, the
    attendee list or the time.
    """
    d = PolicyDecision(allowed=True)

    if calendar_id != policy.calendar_id:
        d.allowed = False
        d.violations.append("calendar_not_owner_controlled")

    allowed = {r.lower() for r in policy.allowed_recipients} | {
        policy.account_id.lower()
    }
    for person in attendees:
        if person.strip().lower() not in allowed:
            d.allowed = False
            d.violations.append("attendee_not_allowlisted")

    if not slot_was_offered:
        d.allowed = False
        d.violations.append("slot_was_never_offered")

    if selection_is_ambiguous:
        d.allowed = False
        d.violations.append("ambiguous_slot_selection")

    for v in slot_violations:
        d.allowed = False
        d.violations.append(f"slot_{v}" if not v.startswith("slot_") else v)

    if task_version_at_proposal != current_task_version:
        d.allowed = False
        d.violations.append("stale_proposal_task_version")

    if already_booked_event_id:
        d.allowed = False
        d.violations.append("task_already_has_event")

    if d.allowed:
        d.reasons.append(
            "slot was offered by the agent, unambiguously selected, inside policy"
        )
    return d


def check_confirmation_dependency(
    *,
    event_state: str | None,
    event_provider_id: str | None,
) -> PolicyDecision:
    """A confirmation may only be sent once the event is *known* to exist.

    The dependency runs one way: the email depends on the booking, never the
    reverse. An UNKNOWN booking outcome does not authorise a confirmation.
    """
    d = PolicyDecision(allowed=True)
    if event_state != "SUCCEEDED" or not event_provider_id:
        d.allowed = False
        d.violations.append("dependency_unmet")
        d.requires_review = event_state in {"UNKNOWN", "IN_FLIGHT"}
    else:
        d.reasons.append(f"calendar event {event_provider_id} confirmed before sending")
    return d


def check_subject(subject: str) -> bool:
    return bool(subject) and len(subject) <= 200

