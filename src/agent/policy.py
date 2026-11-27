"""Deterministic policy gate.

Every decision here is computed from trusted configuration and verified task
state. Model output and message content are inputs to be checked, never
authorities. No keyword-based global refusal: suspicious-looking text is marked
for provenance, but legitimate processing continues.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from .config import PolicyConfig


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

    if policy.disclosure.split("—")[-1].strip()[:20] not in body:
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


def check_subject(subject: str) -> bool:
    return bool(subject) and len(subject) <= 200
