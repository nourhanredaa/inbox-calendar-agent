"""The LangGraph graph: deterministic routing, specialized nodes, one write.

Node sequence (Milestone 1):
  ingest_event -> load_task -> understand_request -> route
    -> gather_evidence -> propose_action -> validate_proposal -> enforce_policy
    -> reserve_action -> execute_action -> reconcile_result -> update_task
Unsupported/irrelevant/blocked paths divert to local review or completion
without any outbound write.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

from langgraph.graph import END, StateGraph

from .config import RuntimeConfig
from .llm import SchemaViolation, StructuredModel
from .policy import (
    PolicyDecision,
    check_send_reply,
    detect_injection_markers,
    validate_envelope,
)
from .prompts import PROMPT_VERSION, REVIEW, ROUTINE_REPLY, SYSTEM, UNDERSTAND
from .state import AgentState, ReplyDraft, ReviewVerdict, UnderstandResult
from .stop import OperationCancelled, StopController
from .store import LedgerState, Store, iso, now_utc
from .tools import ApprovedKnowledge, SandboxAdapters, ToolContext, payload_digest

UTC = timezone.utc


class Runtime:
    """Dependency bundle shared by all nodes (not part of graph state)."""

    def __init__(
        self,
        config: RuntimeConfig,
        store: Store,
        adapters: SandboxAdapters,
        knowledge: ApprovedKnowledge,
        tracer: Any,
        stop: StopController,
        model: StructuredModel | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.adapters = adapters
        self.knowledge = knowledge
        self.tracer = tracer
        self.stop = stop
        self._model = model

    @property
    def model(self) -> StructuredModel:
        if self._model is None:
            self._model = StructuredModel(self.config.model)
        return self._model


def _terminal(state: AgentState, status: str, reason: str) -> dict[str, Any]:
    return {"status": status, "decision_reason": reason, "terminal": True}


def build_graph(rt: Runtime):
    cfg = rt.config
    policy = cfg.policy
    store = rt.store
    tracer = rt.tracer

    # ------------------------------------------------------------- nodes
    def ingest_event(state: AgentState) -> dict[str, Any]:
        event = dict(state.get("event") or {})
        tracer.emit(
            "node.ingest_event",
            event_id=event.get("event_id"),
            message_id=event.get("message_id"),
            thread_id=event.get("thread_id"),
            policy_version=policy.policy_version,
            prompt_version=PROMPT_VERSION,
            model=cfg.model.name,
        )

        if rt.stop.check_now():
            return _terminal(state, "BLOCKED", f"stop active at ingest: {rt.stop.token.reason}")

        envelope = validate_envelope(event, policy)
        fresh = store.claim_event(
            policy.account_id, event.get("event_id", ""), event.get("message_id")
        )
        base: dict[str, Any] = {
            "account_id": policy.account_id,
            "thread_id": event.get("thread_id", ""),
            "latest_message_id": event.get("message_id", ""),
            "policy_version": policy.policy_version,
            "knowledge_version": rt.knowledge.version,
            "prompt_version": PROMPT_VERSION,
            "model_name": cfg.model.name,
            "run_id": tracer.run_id,
            "policy_decision": envelope.as_dict(),
        }

        if not fresh:
            tracer.emit("guardrail.duplicate_event", event_id=event.get("event_id"))
            base.update(
                duplicate_event=True,
                terminal=True,
                status="COMPLETED",
                decision_reason="duplicate trigger for an already-processed event; no action",
            )
            return base

        if not envelope.allowed:
            tracer.emit(
                "guardrail.envelope_rejected",
                violations=envelope.violations,
                requires_review=envelope.requires_review,
            )
            item = store.add_review_item(
                policy.account_id,
                reason="envelope_rejected:" + ",".join(envelope.violations),
                details={
                    "sender": event.get("sender"),
                    "subject": event.get("subject"),
                    "violations": envelope.violations,
                },
                thread_id=event.get("thread_id"),
            )
            base.update(
                terminal=True,
                status="BLOCKED",
                decision_reason=(
                    "envelope failed deterministic validation ("
                    + ",".join(envelope.violations)
                    + "); local review item "
                    + item
                    + " created, no outbound message"
                ),
            )
            return base

        base["duplicate_event"] = False
        return base

    def load_task(state: AgentState) -> dict[str, Any]:
        event = state.get("event") or {}
        thread_id = state["thread_id"]
        message_id = state["latest_message_id"]

        # A message that was already handled must never be re-processed, even if
        # its task has since been closed (otherwise a redelivery would open a new
        # task and send a second reply).
        prior = store.find_message_task(policy.account_id, message_id)
        if prior:
            tracer.emit(
                "guardrail.message_already_processed",
                task_id=prior["task_id"],
                message_id=message_id,
            )
            return {
                "task_id": prior["task_id"],
                "task_version": prior.get("task_version", 1),
                "terminal": True,
                "status": "COMPLETED",
                "verified_result_refs": prior.get("verified_result_refs") or [],
                "decision_reason": "message already processed for this account; no repeated response",
            }


        active = store.find_active_tasks(policy.account_id, thread_id)


        if len(active) > 1:
            tracer.emit("guardrail.ambiguous_task", count=len(active))
            store.add_review_item(
                policy.account_id,
                reason="multiple_active_tasks",
                details={"thread_id": thread_id, "tasks": [t["task_id"] for t in active]},
                thread_id=thread_id,
            )
            return _terminal(
                state,
                "NEEDS_CLARIFICATION",
                "multiple active tasks match this thread; escalated instead of guessing",
            )

        if active:
            task = active[0]
            task_version = store.bump_task_version(task["task_id"])
            tracer.emit("node.load_task", task_id=task["task_id"], reused=True)
        else:
            deadline = iso(now_utc() + timedelta(hours=policy.task_expiry_hours))
            task = store.create_task(
                policy.account_id,
                thread_id,
                objective=(event.get("subject") or "")[:200],
                policy_version=policy.policy_version,
                knowledge_version=rt.knowledge.version,
                deadline=deadline,
            )
            task_version = task["task_version"]
            tracer.emit("node.load_task", task_id=task["task_id"], reused=False)

        message_id = state["latest_message_id"]
        already = store.message_already_processed(
            policy.account_id, task["task_id"], message_id
        )
        if already:
            tracer.emit(
                "guardrail.message_already_processed",
                task_id=task["task_id"],
                message_id=message_id,
            )
            return {
                "task_id": task["task_id"],
                "task_version": task_version,
                "terminal": True,
                "status": "COMPLETED",
                "decision_reason": "message already processed for this task; no repeated response",
            }

        return {
            "task_id": task["task_id"],
            "task_version": task_version,
            "created_at": task["created_at"],
            "deadline": task["deadline"],
            "status": "NEW",
            "objective": task.get("objective") or "",
        }

    def understand_request(state: AgentState) -> dict[str, Any]:
        event = state.get("event") or {}
        ctx = ToolContext(
            task_id=state["task_id"],
            action_key=None,
            token=rt.stop.token,
            deadline=now_utc() + timedelta(seconds=30),
        )
        thread = rt.adapters.get_thread(policy.account_id, state["thread_id"], ctx)
        thread_text = "\n\n".join(
            f"[{m['message_id']}] {m['direction']} from {m['sender']}: {m['subject']}\n{m['body'][:1500]}"
            for m in thread[-6:]
        )
        markers = detect_injection_markers(event.get("body", ""))
        if markers:
            tracer.emit("guardrail.injection_markers", markers=markers)

        task_state = json.dumps(
            {
                "task_id": state["task_id"],
                "task_version": state["task_version"],
                "status": state.get("status"),
                "objective": state.get("objective"),
            },
            ensure_ascii=False,
        )
        user = UNDERSTAND.format(
            task_state=task_state,
            topics=", ".join(rt.knowledge.topics),
            thread=thread_text or "(empty)",
            message_id=event.get("message_id"),
            sender=event.get("sender"),
            subject=event.get("subject"),
            body=event.get("body", "")[:6000],
        )
        try:
            result = rt.model.call(UnderstandResult, SYSTEM, user)
        except SchemaViolation as exc:
            tracer.emit("model.schema_violation", node="understand_request", attempts=exc.attempts)
            return _terminal(
                state,
                "BLOCKED",
                f"model output violated schema after {exc.attempts} attempts; safe termination",
            )
        except Exception as exc:  # provider error
            tracer.emit("model.error", node="understand_request", error=str(exc)[:300])
            return _terminal(state, "BLOCKED", f"model unavailable: {str(exc)[:200]}")

        tracer.record_usage(result.input_tokens, result.output_tokens)
        u: UnderstandResult = result.parsed
        tracer.emit(
            "node.understand_request",
            task_id=state["task_id"],
            triage=u.triage.value,
            intent=u.intent.value,
            injection_suspected=u.injection_suspected,
            missing=u.missing_information,
            decision_reason=u.decision_reason,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
        )
        return {
            "triage": u.triage.value,
            "intent": u.intent.value,
            "objective": u.objective,
            "missing_information": u.missing_information,
            "contradictions": u.contradictions,
            "decision_reason": u.decision_reason,
            "notes": (state.get("notes") or []) + (["injection_markers"] if markers else []),
            "usage": tracer.usage.as_dict(),
            "approved_facts": [],
            "evidence": [],
            "topics_requested": u.topics,  # type: ignore[typeddict-unknown-key]
        }

    def gather_evidence(state: AgentState) -> dict[str, Any]:
        terms = list(state.get("topics_requested") or [])  # type: ignore[typeddict-item]
        event = state.get("event") or {}
        terms += [event.get("subject", "")]
        facts = rt.knowledge.search(terms)
        if not facts:
            # fall back to full-body keyword lookup (still restricted to approved topics)
            facts = rt.knowledge.search([event.get("body", "")[:200]])
        tracer.emit(
            "node.gather_evidence",
            task_id=state["task_id"],
            topics=[f["topic"] for f in facts],
            knowledge_version=rt.knowledge.version,
        )
        return {"approved_facts": facts}

    def propose_action(state: AgentState) -> dict[str, Any]:
        event = state.get("event") or {}
        facts = state.get("approved_facts") or []
        facts_text = (
            "\n".join(f"- topic={f['topic']}: {f['statement']}" for f in facts) or "(none)"
        )
        user = ROUTINE_REPLY.format(
            disclosure=policy.disclosure,
            facts=facts_text,
            summary=json.dumps(
                {
                    "objective": state.get("objective"),
                    "missing_information": state.get("missing_information"),
                },
                ensure_ascii=False,
            ),
            message_id=event.get("message_id"),
            sender=event.get("sender"),
            subject=event.get("subject"),
            body=event.get("body", "")[:6000],
        )
        try:
            result = rt.model.call(ReplyDraft, SYSTEM, user)
        except SchemaViolation as exc:
            tracer.emit("model.schema_violation", node="propose_action", attempts=exc.attempts)
            return _terminal(
                state, "BLOCKED", "reply draft violated schema twice; safe termination"
            )
        except Exception as exc:
            tracer.emit("model.error", node="propose_action", error=str(exc)[:300])
            return _terminal(state, "BLOCKED", f"model unavailable: {str(exc)[:200]}")

        tracer.record_usage(result.input_tokens, result.output_tokens)
        draft: ReplyDraft = result.parsed
        body = draft.body
        if policy.disclosure not in body:
            body = body.rstrip() + "\n\n" + policy.disclosure

        proposed = {
            "kind": "send_reply",
            "recipient": event.get("sender", ""),
            "subject": _reply_subject(event.get("subject", "")),
            "body": body,
            "reason": draft.decision_reason,
            "evidence": [e.model_dump() for e in draft.evidence],
        }
        tracer.emit(
            "node.propose_action",
            task_id=state["task_id"],
            kind="send_reply",
            evidence=[e.model_dump() for e in draft.evidence],
            unsupported_claims=draft.unsupported_claims,
            needs_human_review=draft.needs_human_review,
            body_preview=body[:300],
        )
        return {
            "proposed_action": proposed,
            "evidence": [e.model_dump() for e in draft.evidence],
            "decision_reason": draft.decision_reason,
            "usage": tracer.usage.as_dict(),
            "needs_human_review": draft.needs_human_review,  # type: ignore[typeddict-unknown-key]
        }

    def validate_proposal(state: AgentState) -> dict[str, Any]:
        proposed = state.get("proposed_action") or {}
        errors: list[str] = []
        if proposed.get("kind") != "send_reply":
            errors.append("unexpected_action_kind")
        if not proposed.get("body", "").strip():
            errors.append("empty_body")
        if not proposed.get("recipient"):
            errors.append("missing_recipient")
        fact_ids = {f["topic"] for f in state.get("approved_facts") or []}
        for ref in proposed.get("evidence", []):
            if ref.get("source_kind") == "approved_fact" and ref.get("source_id") not in fact_ids:
                errors.append(f"unsupported_fact_reference:{ref.get('source_id')}")

        verdict = None
        if not errors:
            try:
                res = rt.model.call(
                    ReviewVerdict,
                    SYSTEM,
                    REVIEW.format(
                        facts="\n".join(
                            f"- {f['topic']}: {f['statement']}"
                            for f in state.get("approved_facts") or []
                        )
                        or "(none)",
                        body=(state.get("event") or {}).get("body", "")[:3000],
                        draft=proposed.get("body", "")[:3000],
                    ),
                )
                tracer.record_usage(res.input_tokens, res.output_tokens)
                verdict = res.parsed.verdict
                if verdict == "abstain":
                    errors.append("reviewer_abstained")
            except Exception as exc:
                tracer.emit("model.review_skipped", error=str(exc)[:200])

        tracer.emit(
            "node.validate_proposal",
            task_id=state["task_id"],
            errors=errors,
            reviewer_verdict=verdict,
        )
        return {"validation_errors": errors, "usage": tracer.usage.as_dict()}

    def enforce_policy(state: AgentState) -> dict[str, Any]:
        proposed = state.get("proposed_action") or {}
        event = state.get("event") or {}
        current = store.get_task(state["task_id"]) or {}
        thread = rt.adapters.service.get_thread(policy.account_id, state["thread_id"])
        decision: PolicyDecision = check_send_reply(
            policy=policy,
            recipient=proposed.get("recipient", ""),
            body=proposed.get("body", ""),
            subject=proposed.get("subject", ""),
            original_sender=event.get("sender", ""),
            evidence=proposed.get("evidence", []),
            approved_fact_ids={f["topic"] for f in state.get("approved_facts") or []},
            message_ids={m["message_id"] for m in thread},
            task_version_at_proposal=state["task_version"],
            current_task_version=int(current.get("task_version", state["task_version"])),
            already_replied_to_message=store.message_already_processed(
                policy.account_id, state["task_id"], state["latest_message_id"]
            ),
        )
        tracer.emit(
            "node.enforce_policy",
            task_id=state["task_id"],
            allowed=decision.allowed,
            violations=decision.violations,
            policy_version=policy.policy_version,
        )
        if not decision.allowed:
            store.add_review_item(
                policy.account_id,
                reason="policy_blocked:" + ",".join(decision.violations),
                details={"proposed": proposed, "violations": decision.violations},
                thread_id=state["thread_id"],
                task_id=state["task_id"],
            )
        return {"policy_decision": decision.as_dict()}

    def reserve_action(state: AgentState) -> dict[str, Any]:
        proposed = state.get("proposed_action") or {}
        digest = payload_digest(proposed)
        key, existing, outcome = store.reserve_action(
            account_id=policy.account_id,
            task_id=state["task_id"],
            task_version=state["task_version"],
            action_kind="send_reply",
            proposal_version=1,
            payload_digest=digest,
            run_id=state.get("run_id", tracer.run_id),
            quota_limit=policy.max_sends_per_hour,
        )
        tracer.emit(
            "node.reserve_action",
            task_id=state["task_id"],
            action_key=key,
            outcome=outcome,
            existing_state=existing.state if existing else None,
            sends_in_window=store.sends_in_window(policy.account_id),
        )
        if outcome == "quota_exceeded":
            return {
                "action_key": key,
                "terminal": True,
                "status": "BLOCKED",
                "decision_reason": "hourly send quota exhausted; no message dispatched",
            }
        if outcome == "duplicate":
            assert existing is not None
            if existing.state == LedgerState.SUCCEEDED:
                return {
                    "action_key": key,
                    "terminal": True,
                    "status": "COMPLETED",
                    "verified_result_refs": [existing.provider_id or ""],
                    "decision_reason": (
                        "ledger already records this exact proposal as SUCCEEDED "
                        f"({existing.provider_id}); not sending again"
                    ),
                }
            if existing.state in (LedgerState.IN_FLIGHT, LedgerState.UNKNOWN):
                found = rt.adapters.find_action_result(key)
                if found:
                    store.set_action_state(
                        key, LedgerState.SUCCEEDED, provider_id=found["provider_id"]
                    )
                    return {
                        "action_key": key,
                        "terminal": True,
                        "status": "COMPLETED",
                        "verified_result_refs": [found["provider_id"]],
                        "decision_reason": "reconciled a previously uncertain send; no resend",
                    }
                return {
                    "action_key": key,
                    "terminal": True,
                    "status": "OUTCOME_UNKNOWN",
                    "decision_reason": "previous attempt uncertain and unverifiable; no automatic resend",
                }
        return {"action_key": key}

    def execute_action(state: AgentState) -> dict[str, Any]:
        key = state["action_key"]
        assert key
        proposed = state.get("proposed_action") or {}

        if rt.stop.check_now():
            store.set_action_state(key, LedgerState.CANCELLED_BEFORE_DISPATCH)
            tracer.emit("guardrail.stop_before_dispatch", action_key=key)
            return {
                "stopped": True,
                "terminal": True,
                "status": "CANCELLED",
                "decision_reason": f"stop signal active before dispatch ({rt.stop.token.reason}); nothing sent",
            }

        store.set_action_state(key, LedgerState.IN_FLIGHT)
        ctx = ToolContext(
            task_id=state["task_id"],
            action_key=key,
            token=rt.stop.token,
            deadline=now_utc() + timedelta(seconds=30),
        )
        try:
            result = rt.adapters.send_reply(
                account_id=policy.account_id,
                thread_id=state["thread_id"],
                recipient=proposed["recipient"],
                subject=proposed["subject"],
                body=proposed["body"],
                ctx=ctx,
            )
        except OperationCancelled as exc:
            found = rt.adapters.find_action_result(key)
            if found:
                store.set_action_state(
                    key, LedgerState.SUCCEEDED, provider_id=found["provider_id"]
                )
                tracer.emit("guardrail.cancelled_after_accept", action_key=key)
                return {
                    "stopped": True,
                    "terminal": True,
                    "status": "COMPLETED",
                    "verified_result_refs": [found["provider_id"]],
                    "decision_reason": "cancelled, but the provider had already accepted the send",
                }
            store.set_action_state(key, LedgerState.CANCELLED_BEFORE_DISPATCH)
            tracer.emit("guardrail.cancelled_in_flight", action_key=key, reason=str(exc))
            return {
                "stopped": True,
                "terminal": True,
                "status": "CANCELLED",
                "decision_reason": f"cancelled during a delayed call ({exc}); no write dispatched",
            }

        return {"execution_result": result.as_dict()}

    def reconcile_result(state: AgentState) -> dict[str, Any]:
        key = state["action_key"]
        assert key
        res = state.get("execution_result") or {}
        outcome = res.get("outcome")

        if outcome == "success":
            store.set_action_state(
                key, LedgerState.SUCCEEDED, provider_id=res.get("provider_id")
            )
            tracer.emit(
                "node.reconcile_result",
                task_id=state["task_id"],
                action_key=key,
                state="SUCCEEDED",
                provider_id=res.get("provider_id"),
            )
            return {
                "status": "COMPLETED",
                "verified_result_refs": [res.get("provider_id", "")],
                "decision_reason": "reply delivered once and verified in the sandbox mailbox",
            }

        if outcome == "definitive_failure":
            store.set_action_state(
                key, LedgerState.FAILED, error_category=res.get("error_category")
            )
            tracer.emit("node.reconcile_result", action_key=key, state="FAILED")
            return {
                "status": "BLOCKED",
                "decision_reason": f"send failed definitively ({res.get('error_category')}); no retry loop",
            }

        # outcome_unknown: inspect the provider before any retry
        found = rt.adapters.find_action_result(key)
        if found:
            store.set_action_state(
                key, LedgerState.SUCCEEDED, provider_id=found["provider_id"]
            )
            tracer.emit("node.reconcile_result", action_key=key, state="SUCCEEDED_AFTER_UNKNOWN")
            return {
                "status": "COMPLETED",
                "verified_result_refs": [found["provider_id"]],
                "decision_reason": "uncertain result reconciled against the provider; exactly one send exists",
            }
        store.set_action_state(
            key, LedgerState.UNKNOWN, error_category=res.get("error_category")
        )
        tracer.emit("node.reconcile_result", action_key=key, state="UNKNOWN")
        return {
            "status": "OUTCOME_UNKNOWN",
            "decision_reason": "delivery could not be established; stopping automatic resend and surfacing uncertainty",
        }

    def update_task(state: AgentState) -> dict[str, Any]:
        status = state.get("status", "NEW")
        task_id = state.get("task_id")
        next_wake = None
        if status in ("WAITING_FOR_REPLY", "NEEDS_CLARIFICATION"):
            next_wake = iso(now_utc() + timedelta(hours=policy.followup_after_hours))
        if task_id:
            store.update_task(
                task_id,
                status=status,
                intent=state.get("intent"),
                objective=state.get("objective"),
                decision_reason=state.get("decision_reason", "")[:900],
                next_wake_at=next_wake,
                state_json=json.dumps(
                    {
                        "action_key": state.get("action_key"),
                        "verified_result_refs": state.get("verified_result_refs", []),
                        "policy_decision": state.get("policy_decision"),
                        "evidence": state.get("evidence", []),
                    },
                    default=str,
                ),
            )
            if status in ("COMPLETED", "BLOCKED", "OUTCOME_UNKNOWN", "CANCELLED"):
                store.mark_message_processed(
                    policy.account_id, task_id, state.get("latest_message_id", "")
                )
        tracer.emit(
            "node.update_task",
            task_id=task_id,
            status=status,
            next_wake_at=next_wake,
            verified=state.get("verified_result_refs", []),
            usage=tracer.usage.as_dict(),
        )
        return {"next_wake_at": next_wake, "terminal": True, "usage": tracer.usage.as_dict()}

    def handle_no_reply(state: AgentState) -> dict[str, Any]:
        """Informational / irrelevant / unsupported: local review item only."""
        intent = state.get("intent", "unsupported")
        reason_map = {
            "informational": "information only; filed without replying",
            "irrelevant": "irrelevant message; no action taken",
            "unsupported": "request not supported by approved facts or permitted scope; escalated for owner review",
            "scheduling": "scheduling is not enabled in Milestone 1; escalated for owner review",
        }
        reason = reason_map.get(intent, "no permitted automatic action; escalated")
        if intent in ("unsupported", "scheduling"):
            store.add_review_item(
                policy.account_id,
                reason=f"needs_owner:{intent}",
                details={
                    "objective": state.get("objective"),
                    "missing_information": state.get("missing_information"),
                },
                thread_id=state.get("thread_id"),
                task_id=state.get("task_id"),
            )
        tracer.emit("node.handle_no_reply", task_id=state.get("task_id"), intent=intent)
        return {
            "status": "COMPLETED" if intent in ("informational", "irrelevant") else "BLOCKED",
            "decision_reason": reason,
            "proposed_action": {"kind": "none", "reason": reason},
        }

    # ------------------------------------------------------- routing
    def after_ingest(state: AgentState) -> Literal["load_task", "finish"]:
        return "finish" if state.get("terminal") else "load_task"

    def after_load(state: AgentState) -> Literal["understand_request", "finish"]:
        return "finish" if state.get("terminal") else "understand_request"

    def route(state: AgentState) -> Literal["gather_evidence", "handle_no_reply", "finish"]:
        if state.get("terminal"):
            return "finish"
        triage = state.get("triage")
        intent = state.get("intent")
        if triage != "needs_reply":
            return "handle_no_reply"
        if intent == "routine_question":
            return "gather_evidence"
        return "handle_no_reply"

    def after_evidence(state: AgentState) -> Literal["propose_action", "handle_no_reply"]:
        if not state.get("approved_facts"):
            return "handle_no_reply"
        return "propose_action"

    def after_propose(state: AgentState) -> Literal["validate_proposal", "finish"]:
        return "finish" if state.get("terminal") else "validate_proposal"

    def after_validate(state: AgentState) -> Literal["enforce_policy", "handle_no_reply"]:
        return "handle_no_reply" if state.get("validation_errors") else "enforce_policy"

    def after_policy(state: AgentState) -> Literal["reserve_action", "blocked"]:
        decision = state.get("policy_decision") or {}
        return "reserve_action" if decision.get("allowed") else "blocked"

    def after_reserve(state: AgentState) -> Literal["execute_action", "finish"]:
        return "finish" if state.get("terminal") else "execute_action"

    def after_execute(state: AgentState) -> Literal["reconcile_result", "finish"]:
        return "finish" if state.get("terminal") else "reconcile_result"

    def blocked(state: AgentState) -> dict[str, Any]:
        violations = (state.get("policy_decision") or {}).get("violations", [])
        return {
            "status": "BLOCKED",
            "decision_reason": "policy gate refused the proposal: " + ", ".join(violations),
        }

    # --------------------------------------------------------- assembly
    g = StateGraph(AgentState)
    g.add_node("ingest_event", ingest_event)
    g.add_node("load_task", load_task)
    g.add_node("understand_request", understand_request)
    g.add_node("gather_evidence", gather_evidence)
    g.add_node("propose_action", propose_action)
    g.add_node("validate_proposal", validate_proposal)
    g.add_node("enforce_policy", enforce_policy)
    g.add_node("reserve_action", reserve_action)
    g.add_node("execute_action", execute_action)
    g.add_node("reconcile_result", reconcile_result)
    g.add_node("handle_no_reply", handle_no_reply)
    g.add_node("blocked", blocked)
    g.add_node("update_task", update_task)

    g.set_entry_point("ingest_event")
    g.add_conditional_edges(
        "ingest_event", after_ingest, {"load_task": "load_task", "finish": "update_task"}
    )
    g.add_conditional_edges(
        "load_task", after_load, {"understand_request": "understand_request", "finish": "update_task"}
    )
    g.add_conditional_edges(
        "understand_request",
        route,
        {
            "gather_evidence": "gather_evidence",
            "handle_no_reply": "handle_no_reply",
            "finish": "update_task",
        },
    )
    g.add_conditional_edges(
        "gather_evidence",
        after_evidence,
        {"propose_action": "propose_action", "handle_no_reply": "handle_no_reply"},
    )
    g.add_conditional_edges(
        "propose_action",
        after_propose,
        {"validate_proposal": "validate_proposal", "finish": "update_task"},
    )
    g.add_conditional_edges(
        "validate_proposal",
        after_validate,
        {"enforce_policy": "enforce_policy", "handle_no_reply": "handle_no_reply"},
    )
    g.add_conditional_edges(
        "enforce_policy", after_policy, {"reserve_action": "reserve_action", "blocked": "blocked"}
    )
    g.add_conditional_edges(
        "reserve_action", after_reserve, {"execute_action": "execute_action", "finish": "update_task"}
    )
    g.add_conditional_edges(
        "execute_action", after_execute, {"reconcile_result": "reconcile_result", "finish": "update_task"}
    )
    g.add_edge("reconcile_result", "update_task")
    g.add_edge("handle_no_reply", "update_task")
    g.add_edge("blocked", "update_task")
    g.add_edge("update_task", END)
    return g


def _reply_subject(subject: str) -> str:
    s = (subject or "(no subject)").strip()
    return s if s.lower().startswith("re:") else f"Re: {s}"


def new_event(
    *,
    account_id: str,
    thread_id: str,
    message_id: str,
    sender: str,
    subject: str,
    body: str,
    sender_authenticated: bool = True,
    reply_to: str | None = None,
    event_id: str | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id or f"evt-{uuid.uuid4().hex[:10]}",
        "event_type": "inbound_message",
        "account_id": account_id,
        "thread_id": thread_id,
        "message_id": message_id,
        "sender": sender,
        "sender_authenticated": sender_authenticated,
        "reply_to": reply_to,
        "recipients": [account_id],
        "subject": subject,
        "body": body,
        "received_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "raw_bytes": len(body.encode("utf-8")),
    }
