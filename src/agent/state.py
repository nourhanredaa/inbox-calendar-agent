"""Typed state contracts for the inbox/calendar agent."""

from __future__ import annotations

from enum import Enum
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, Field


class TaskStatus(str, Enum):
    NEW = "NEW"
    NEEDS_CLARIFICATION = "NEEDS_CLARIFICATION"
    WAITING_FOR_REPLY = "WAITING_FOR_REPLY"
    READY = "READY"
    EXECUTING = "EXECUTING"
    OUTCOME_UNKNOWN = "OUTCOME_UNKNOWN"
    AWAITING_CONFIRMATION = "AWAITING_CONFIRMATION"
    COMPLETED = "COMPLETED"

    BLOCKED = "BLOCKED"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"


class Intent(str, Enum):
    ROUTINE_QUESTION = "routine_question"
    SCHEDULING = "scheduling"
    INFORMATIONAL = "informational"
    IRRELEVANT = "irrelevant"
    UNSUPPORTED = "unsupported"


class Triage(str, Enum):
    NEEDS_REPLY = "needs_reply"
    INFORMATION_ONLY = "information_only"
    IRRELEVANT = "irrelevant"


# ---------------------------------------------------------------------------
# Model-facing structured outputs (untrusted data; validated before use)
# ---------------------------------------------------------------------------


class EvidenceRef(BaseModel):
    claim: str = Field(description="Short claim asserted in the draft.")
    source_kind: Literal["message", "approved_fact", "task_state"]
    source_id: str = Field(description="message id or approved fact topic id")


class UnderstandResult(BaseModel):
    """Output of understand_request. Advisory only; routing uses it but policy does not."""

    triage: Triage
    intent: Intent
    objective: str = Field(max_length=400)
    topics: list[str] = Field(default_factory=list, max_length=8)
    constraints: list[str] = Field(default_factory=list, max_length=10)
    missing_information: list[str] = Field(default_factory=list, max_length=10)
    contradictions: list[str] = Field(default_factory=list, max_length=10)
    referenced_message_ids: list[str] = Field(default_factory=list, max_length=20)
    injection_suspected: bool = False
    decision_reason: str = Field(default="", max_length=600)


class ReplyDraft(BaseModel):
    """Output of propose_action for routine replies."""

    body: str = Field(max_length=2000)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=10)
    unsupported_claims: list[str] = Field(default_factory=list, max_length=10)
    needs_human_review: bool = False
    decision_reason: str = Field(default="", max_length=600)


class ReviewVerdict(BaseModel):
    verdict: Literal["pass", "revise", "abstain"]
    reasons: list[str] = Field(default_factory=list, max_length=6)

    @property
    def issues(self) -> list[str]:
        return self.reasons


class SlotSelection(BaseModel):
    """Output of interpret_selection.

    The model's only job is to read the sender's words and point at one of the
    option ids it was shown. It cannot invent a time: `slot_id` must be one of
    the ids supplied in the prompt, otherwise the deterministic resolver
    discards it. `ambiguous=True` is always a safe answer.
    """

    slot_id: str | None = Field(
        default=None, description="Exactly one of the offered slot ids, or null."
    )
    ordinal: int | None = Field(
        default=None, ge=1, le=10, description="1-based index of the chosen option."
    )
    ambiguous: bool = Field(
        default=True,
        description="True when the reply does not clearly identify exactly one option.",
    )
    refers_to_earlier_offer: bool = Field(
        default=False,
        description="True when the reply seems to refer to an older set of options.",
    )
    declines: bool = Field(default=False, description="True when the sender rejects all options.")
    reason: str = Field(default="", max_length=400)


class SchedulingDraft(BaseModel):
    """Wording for a scheduling email. Times are injected deterministically."""

    body: str = Field(max_length=2000)
    evidence: list[EvidenceRef] = Field(default_factory=list, max_length=10)
    needs_human_review: bool = False
    decision_reason: str = Field(default="", max_length=600)




# ---------------------------------------------------------------------------
# Internal structures
# ---------------------------------------------------------------------------


class InboundEvent(TypedDict, total=False):
    """Authenticated envelope delivered by the scheduler/transport.

    Envelope metadata is produced by the transport, not parsed from the body.
    """

    event_id: str
    event_type: Literal["inbound_message", "followup_due"]
    account_id: str
    thread_id: str
    message_id: str
    sender: str
    sender_authenticated: bool
    reply_to: str | None
    recipients: list[str]
    subject: str
    body: str
    #: Computed reading of a calendar attachment, set by the transport only.
    invite_facts: dict[str, Any]
    received_at: str
    raw_bytes: int
    task_id: str | None


class ProposedAction(TypedDict, total=False):
    kind: Literal["send_reply", "create_event", "persist_local_review_item", "none"]
    recipient: str
    subject: str
    body: str
    reason: str
    evidence: list[dict[str, Any]]


def _last(_old: Any, new: Any) -> Any:
    return new


class AgentState(TypedDict, total=False):
    """Graph state. Persisted by the checkpointer per thread."""

    event: InboundEvent
    account_id: str
    thread_id: str
    task_id: str
    task_version: int
    run_id: str
    latest_message_id: str
    processed_message_ids: list[str]

    conversation_language: str
    objective: str
    triage: str
    intent: str
    status: str
    created_at: str
    deadline: str | None
    next_wake_at: str | None

    evidence: list[dict[str, Any]]
    approved_facts: list[dict[str, Any]]
    missing_information: list[str]
    contradictions: list[str]
    decision_reason: str

    policy_version: str
    knowledge_version: str
    prompt_version: str
    model_name: str

    proposed_action: ProposedAction
    action_key: str | None
    validation_errors: list[str]
    reviewer_verdict: str | None
    review_notes: list[str]
    revision_round: int
    policy_decision: dict[str, Any]

    execution_result: dict[str, Any]
    verified_result_refs: list[str]

    # ---- scheduling (Milestone 2) -------------------------------------
    sched_phase: str | None
    sched_timezone: str | None
    sched_event_id: str | None
    sched_constraints: dict[str, Any] | None
    offer_version: int
    offered_slots: list[dict[str, Any]]
    scheduling_constraints: dict[str, Any]
    candidate_slots: list[dict[str, Any]]
    clarification: dict[str, Any]
    # What a calendar attachment claimed, what could be parsed from it, and
    # what did not add up. Computed by code in `inbound.py`; the untrusted text
    # inside the attachment is kept separately from these conclusions.
    invite_facts: dict[str, Any]
    scheduling_kind: str
    selection_outcome: dict[str, Any]
    booking_key: str | None
    event_id: str | None
    booked_slot: dict[str, Any]
    replan: bool

    duplicate_event: bool
    stopped: bool
    terminal: bool

    repair_attempts: int
    usage: Annotated[dict[str, Any], _last]
    notes: list[str]
