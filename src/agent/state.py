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

    duplicate_event: bool
    stopped: bool
    terminal: bool
    repair_attempts: int
    usage: Annotated[dict[str, Any], _last]
    notes: list[str]
