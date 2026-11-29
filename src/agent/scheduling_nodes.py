"""Scheduling nodes for the graph.

Kept in their own module so the Milestone 1 reply path in `graph.py` stays
readable. Everything that *decides* a time is deterministic (`scheduling.py`);
the model only writes prose and maps a reply onto an id it was shown.

Ordering guarantees implemented here:

* the calendar write happens first and stands alone;
* the confirmation email is a separate durable action that is only *reserved*
  once the booking row is SUCCEEDED (`depends_on`), so a failed email can never
  undo or duplicate a booking, and a booking never waits for an email;
* a reply is matched only against the options that were really sent, and
  anything ambiguous becomes a question.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

from typing import Any

from .policy import check_confirmation_dependency, check_create_event, check_send_reply
from .prompts import (
    SCHEDULING_CLARIFY,
    SCHEDULING_CONFIRM,
    SCHEDULING_OFFER,
    SELECT_SLOT,
    SYSTEM,
)
from .scheduling import (
    ClarificationNeeded,
    Constraints,
    Slot,
    candidate_slots,
    parse_constraints,
    resolve_selection,
    slots_block,
    validate_slot,
)
from .state import AgentState, SchedulingDraft, SlotSelection
from .store import LedgerState, now_utc
from .tools import ToolContext, payload_digest

UTC = timezone.utc


def _slot_from_row(row: dict[str, Any]) -> Slot:
    return Slot(
        start_utc=row["start_utc"],
        end_utc=row["end_utc"],
        slot_id=row["slot_id"],
        ordinal=int(row["ordinal"]),
    )


def build_scheduling_nodes(rt: Any) -> dict[str, Any]:
    cfg = rt.config
    policy = cfg.policy
    store = rt.store
    tracer = rt.tracer

    def _ctx(task_id: str, action_key: str | None = None) -> ToolContext:
        return ToolContext(
            task_id=task_id,
            action_key=action_key,
            token=rt.stop.token,
            deadline=now_utc() + timedelta(seconds=30),
        )

    # ------------------------------------------------------------------
    def load_scheduling_state(state: AgentState) -> dict[str, Any]:
        """Trusted task state: what we already offered, chose, or booked."""
        task_id = state["task_id"]
        sched = store.get_scheduling_state(task_id) or {}
        offers = store.offered_slots(task_id) if sched else []
        tracer.emit(
            "node.load_scheduling_state",
            task_id=task_id,
            phase=sched.get("phase"),
            offer_version=sched.get("offer_version", 0),
            offered=[o["slot_id"] for o in offers],
            event_id=sched.get("event_id"),
        )
        return {
            "sched_phase": sched.get("phase"),  # type: ignore[typeddict-unknown-key]
            "offer_version": int(sched.get("offer_version") or 0),  # type: ignore[typeddict-unknown-key]
            "offered_slots": offers,  # type: ignore[typeddict-unknown-key]
            "sched_event_id": sched.get("event_id"),  # type: ignore[typeddict-unknown-key]
            "sched_timezone": sched.get("timezone"),  # type: ignore[typeddict-unknown-key]
            "sched_constraints": sched.get("constraints"),  # type: ignore[typeddict-unknown-key]
        }

    # ------------------------------------------------------------------
    def interpret_selection(state: AgentState) -> dict[str, Any]:
        """Map the reply onto one *already offered* option, or ask.

        The ordinal in a phrase like "the second one" is never bound to "the
        newest proposal" by default: it is resolved against the options that
        were actually included in the message this reply is answering.
        """
        event = state.get("event") or {}
        task_id = state["task_id"]
        offers: list[dict[str, Any]] = state.get("offered_slots") or []  # type: ignore[typeddict-item]
        current_version = int(state.get("offer_version") or 0)  # type: ignore[typeddict-item]

        if not offers:
            return {
                "selection_outcome": {  # type: ignore[typeddict-unknown-key]
                    "resolved": False,
                    "reasons": ["no_offered_slots"],
                    "question": "I don't have any times on record for this thread yet.",
                }
            }

        # Which offer did the sender actually see? The message they replied to.
        offered_in = {o.get("offered_in_message_id") for o in offers}
        thread = rt.adapters.service.get_thread(policy.account_id, state["thread_id"])
        offer_message = ""
        for m in thread:
            if m["message_id"] in offered_in:
                offer_message = m["body"][:2000]

        reply_body = event.get("body", "")
        all_rows = store.all_offers(task_id)
        versions = sorted({int(o["offer_version"]) for o in all_rows})

        # Which proposal is this reply answering? Only evidence decides:
        # a quoted time/date from an older offer, or the fact that there is
        # only one offer in play. "Newest" is never assumed.
        quoted_versions = {
            int(o["offer_version"]) for o in all_rows if _quotes_offer(reply_body, o)
        }
        if len(quoted_versions) == 1:
            target_version = quoted_versions.pop()
        elif len(quoted_versions) > 1:
            tracer.emit(
                "node.interpret_selection",
                task_id=task_id,
                current_offer_version=current_version,
                resolved=False,
                reasons=["reply_matches_several_offers"],
            )
            return {
                "selection_outcome": {  # type: ignore[typeddict-unknown-key]
                    "resolved": False,
                    "reasons": ["reply_matches_several_offers"],
                    "question": (
                        "I have sent you more than one set of times and your reply could "
                        "match either. Could you repeat the exact date and start time?"
                    ),
                }
            }
        elif len(versions) > 1:
            # Several proposals outstanding and nothing in the reply ties it to
            # one of them: ask rather than guess the newest.
            tracer.emit(
                "node.interpret_selection",
                task_id=task_id,
                current_offer_version=current_version,
                resolved=False,
                reasons=["multiple_offers_no_anchor"],
            )
            return {
                "selection_outcome": {  # type: ignore[typeddict-unknown-key]
                    "resolved": False,
                    "reasons": ["multiple_offers_no_anchor"],
                    "question": (
                        "I have sent you more than one set of times, so I am not sure which "
                        "one you are answering. Could you give the exact date and start time?"
                    ),
                }
            }
        else:
            target_version = current_version

        target_offers = [o for o in all_rows if int(o["offer_version"]) == target_version]
        slot_objs = [_slot_from_row(o) for o in target_offers]

        options_text = "\n".join(
            f"{s.ordinal}) id={s.slot_id} {s.local_label(policy.timezone)}" for s in slot_objs
        )

        model_slot_id: str | None = None
        model_ordinal: int | None = None
        model_ambiguous = True
        model_reason = ""
        declines = False
        try:
            res = rt.model.call(
                SlotSelection,
                SYSTEM,
                SELECT_SLOT.format(
                    options=options_text,
                    offer_message=offer_message or "(the offer message is not in the thread)",
                    message_id=event.get("message_id"),
                    body=reply_body[:4000],
                ),
            )
            tracer.record_usage(res.input_tokens, res.output_tokens)
            sel: SlotSelection = res.parsed
            model_slot_id = sel.slot_id
            model_ordinal = sel.ordinal
            model_ambiguous = sel.ambiguous or sel.refers_to_earlier_offer
            model_reason = sel.reason
            declines = sel.declines
        except Exception as exc:  # model unavailable: ask, never guess
            tracer.emit("model.error", node="interpret_selection", error=str(exc)[:200])
            model_ambiguous = True

        # The resolver is told the *real* current version and the version the
        # reply is being resolved against, so a reply to a superseded proposal
        # can never be silently applied to the newest one.
        outcome = resolve_selection(
            offered=slot_objs,
            current_proposal_version=current_version,
            offered_proposal_version=target_version,
            model_slot_id=model_slot_id,
            model_ordinal=model_ordinal,
            model_ambiguous=model_ambiguous,
            message_text=reply_body,
        )

        tracer.emit(
            "node.interpret_selection",
            task_id=task_id,
            offer_version_used=target_version,
            current_offer_version=current_version,
            model_slot_id=model_slot_id,
            model_ordinal=model_ordinal,
            model_ambiguous=model_ambiguous,
            resolved=outcome.resolved,
            reasons=outcome.reasons,
            declines=declines,
            model_reason=model_reason[:200],
        )
        if declines and not outcome.resolved:
            return {
                "selection_outcome": {  # type: ignore[typeddict-unknown-key]
                    "resolved": False,
                    "reasons": ["sender_declined_all_options"],
                    "question": (
                        "None of those times work. Could you tell me which days and "
                        "hours suit you, and in which timezone?"
                    ),
                }
            }
        if not outcome.resolved:
            return {
                "selection_outcome": {  # type: ignore[typeddict-unknown-key]
                    "resolved": False,
                    "reasons": outcome.reasons,
                    "question": outcome.question,
                }
            }
        assert outcome.slot is not None
        store.upsert_scheduling_state(
            task_id=task_id,
            account_id=policy.account_id,
            thread_id=state["thread_id"],
            phase="SELECTED",
            selected_slot_id=outcome.slot.slot_id,
        )
        return {
            "selection_outcome": {  # type: ignore[typeddict-unknown-key]
                "resolved": True,
                "reasons": outcome.reasons,
                "slot": outcome.slot.as_dict(),
                "offer_version": target_version,
            }
        }

    # ------------------------------------------------------------------
    def plan_scheduling(state: AgentState) -> dict[str, Any]:
        """Derive constraints and candidate times deterministically."""
        event = state.get("event") or {}
        task_id = state["task_id"]
        now = now_utc()
        known_tz = state.get("sched_timezone")  # type: ignore[typeddict-item]

        # An attachment that contradicts itself ends the planning branch here.
        # Searching for free time would imply we know which time was meant, and
        # we do not: an impossible DTSTART or a body naming another timezone is
        # a question for the sender, not a defect to repair in private.
        #
        # On the trust of `invite_facts`: its *provenance* is reliable — only
        # the transport sets it, so a message cannot fabricate one by writing
        # persuasive prose, and the findings are this system's own conclusions.
        # The invitation's *values* are not: DTSTART, TZID, SUMMARY and the
        # rest are attacker-controlled strings that happen to have been parsed.
        # So findings are trusted enough to refuse on, and values are only ever
        # quoted back to the sender — never used to decide a time.
        facts = dict(event.get("invite_facts") or {})
        findings = [dict(f) for f in facts.get("findings") or []]
        if facts and findings:
            questions = _invite_questions(findings, facts)
            tracer.emit(
                "node.plan_scheduling",
                task_id=task_id,
                invite_findings=[f.get("code") for f in findings],
                clarification="invitation_not_usable",
            )
            store.upsert_scheduling_state(
                task_id=task_id,
                account_id=policy.account_id,
                thread_id=state["thread_id"],
                phase="CLARIFYING",
            )
            return {
                "invite_facts": facts,  # type: ignore[typeddict-unknown-key]
                "clarification": {  # type: ignore[typeddict-unknown-key]
                    "reasons": [f.get("code", "invite_problem") for f in findings],
                    "questions": questions,
                },
                "candidate_slots": [],  # type: ignore[typeddict-unknown-key]
            }

        # Two clocks, deliberately distinct. `now` decides what is still
        # bookable; `received_at` decides what "tomorrow" meant. Re-running this
        # task a day later must not move the sender's date, so the anchor comes
        # from the message, never from the run.
        received_at = _received_at(event, now)
        parsed = parse_constraints(
            event.get("body", ""),
            now,
            policy=policy,
            message_id=event.get("message_id", ""),
            known_timezone=known_tz,
            received_at=received_at,
        )

        if isinstance(parsed, ClarificationNeeded):
            tracer.emit(
                "node.plan_scheduling",
                task_id=task_id,
                clarification=parsed.reasons,
            )
            store.upsert_scheduling_state(
                task_id=task_id,
                account_id=policy.account_id,
                thread_id=state["thread_id"],
                phase="CLARIFYING",
            )
            return {
                "clarification": parsed.as_dict(),  # type: ignore[typeddict-unknown-key]
                "candidate_slots": [],  # type: ignore[typeddict-unknown-key]
            }

        ctx = _ctx(task_id)
        busy = rt.adapters.get_free_busy(
            datetime.fromisoformat(parsed.earliest_utc),
            datetime.fromisoformat(parsed.latest_utc),
            ctx,
        )
        slots = candidate_slots(parsed, busy, policy, now, limit=2)
        ref = parsed.time_reference or {}
        tracer.emit(
            "node.plan_scheduling",
            task_id=task_id,
            timezone=parsed.timezone,
            duration=parsed.duration_minutes,
            busy_blocks=len(busy),
            candidates=[s.slot_id for s in slots],
            # A date interpretation nobody can audit is one nobody should
            # trust: the sender's words, our reading of them, the anchor and
            # where the timezone came from all go in the trace together.
            date_raw_text=(ref.get("raw_text") or "")[:200],
            date_interpretation=ref.get("interpretation"),
            date_kind=ref.get("kind"),
            date_anchor_utc=ref.get("anchor_utc") or received_at.isoformat(timespec="seconds"),
            timezone_source=ref.get("timezone_source")
            or ("task" if known_tz else "owner_default"),
        )

        if not slots:
            return {
                "clarification": {  # type: ignore[typeddict-unknown-key]
                    "reasons": ["no_available_slot"],
                    "questions": [
                        "I could not find a free time inside the owner's working hours "
                        f"in the next {policy.booking_horizon_days} days. "
                        "Could you suggest a different week?"
                    ],
                },
                "candidate_slots": [],  # type: ignore[typeddict-unknown-key]
            }
        store.upsert_scheduling_state(
            task_id=task_id,
            account_id=policy.account_id,
            thread_id=state["thread_id"],
            phase="COLLECTING",
            constraints=parsed.as_dict(),
            timezone_name=parsed.timezone,
        )
        return {
            "scheduling_constraints": parsed.as_dict(),  # type: ignore[typeddict-unknown-key]
            "candidate_slots": [s.as_dict() for s in slots],  # type: ignore[typeddict-unknown-key]
        }

    # ------------------------------------------------------------------
    def _draft_scheduling_message(state: AgentState, prompt: str) -> tuple[str, list[dict], str]:
        try:
            res = rt.model.call(SchedulingDraft, SYSTEM, prompt)
        except Exception as exc:
            tracer.emit("model.error", node="scheduling_draft", error=str(exc)[:200])
            return "", [], f"model unavailable: {str(exc)[:160]}"
        tracer.record_usage(res.input_tokens, res.output_tokens)
        draft: SchedulingDraft = res.parsed
        body = draft.body
        if policy.disclosure not in body:
            body = body.rstrip() + "\n\n" + policy.disclosure
        return body, [e.model_dump() for e in draft.evidence], draft.decision_reason

    def propose_slots(state: AgentState) -> dict[str, Any]:
        """Draft the email that offers the deterministic candidates."""
        event = state.get("event") or {}
        slots = [Slot(**{k: v for k, v in s.items()}) for s in state.get("candidate_slots") or []]  # type: ignore[typeddict-item]
        tz_name = (state.get("scheduling_constraints") or {}).get("timezone", policy.timezone)  # type: ignore[typeddict-item]
        options = slots_block(slots, tz_name)
        facts = rt.knowledge.search(["office_hours", "meeting_defaults"])
        body, evidence, reason = _draft_scheduling_message(
            state,
            SCHEDULING_OFFER.format(
                disclosure=policy.disclosure,
                options=options,
                facts="\n".join(f"- topic={f['topic']}: {f['statement']}" for f in facts)
                or "(none)",
                message_id=event.get("message_id"),
                sender=event.get("sender"),
                subject=event.get("subject"),
                body=event.get("body", "")[:4000],
            ),
        )
        if not body:
            return {
                "terminal": True,
                "status": "BLOCKED",
                "decision_reason": reason or "could not draft the scheduling offer",
            }
        # The times are authoritative, not the prose. If the draft does not
        # contain exactly the approved labels — or contains a clock time that is
        # not one of them — the prose is discarded and the message is rebuilt
        # from the approved data. Appending a correct list to text that still
        # names wrong times would leave two contradictory answers in one email.
        labels = [s.local_label(tz_name) for s in slots]
        if not all(label in body for label in labels) or _has_foreign_times(body, labels):
            body = _canonical_offer_body(options, policy.disclosure)
            tracer.emit(
                "guardrail.offer_text_rebuilt",
                task_id=state["task_id"],
                reason="draft did not match the approved times",
            )

        proposed = {
            "kind": "send_reply",
            "recipient": event.get("sender", ""),
            "subject": _reply_subject(event.get("subject", "")),
            "body": body,
            "reason": reason,
            "evidence": evidence
            or [
                {
                    "claim": "offered times",
                    "source_kind": "task_state",
                    "source_id": "offered_slots",
                }
            ],
        }
        tracer.emit(
            "node.propose_slots",
            task_id=state["task_id"],
            slots=[s.slot_id for s in slots],
            body_preview=body[:200],
        )
        return {
            "proposed_action": proposed,
            "evidence": proposed["evidence"],
            "scheduling_kind": "offer",  # type: ignore[typeddict-unknown-key]
            "decision_reason": reason,
            "usage": tracer.usage.as_dict(),
        }

    def propose_clarification(state: AgentState) -> dict[str, Any]:
        """Ask the one question the deterministic layer could not answer.

        The question text comes from whichever layer refused: the constraint
        parser, or the selection resolver (which knows *why* a reply could not
        be mapped onto exactly one offered option). It is never invented here.
        """
        event = state.get("event") or {}
        clarification = dict(state.get("clarification") or {})  # type: ignore[typeddict-item]
        selection = state.get("selection_outcome") or {}  # type: ignore[typeddict-item]
        if not clarification.get("questions") and selection and not selection.get("resolved"):
            question = selection.get("question")
            if question:
                clarification = {
                    "reasons": selection.get("reasons") or [],
                    "questions": [question],
                }
        questions = clarification.get("questions") or [
            "Could you tell me the exact date and start time you would like?"
        ]

        body, evidence, reason = _draft_scheduling_message(
            state,
            SCHEDULING_CLARIFY.format(
                disclosure=policy.disclosure,
                questions="\n".join(f"- {q}" for q in questions),
                message_id=event.get("message_id"),
                sender=event.get("sender"),
                subject=event.get("subject"),
                body=event.get("body", "")[:4000],
            ),
        )
        if not body:
            body = (
                "Hello,\n\n"
                + "\n".join(questions)
                + "\n\n"
                + policy.disclosure
            )
            reason = reason or "deterministic fallback clarification"
        proposed = {
            "kind": "send_reply",
            "recipient": event.get("sender", ""),
            "subject": _reply_subject(event.get("subject", "")),
            "body": body,
            "reason": reason,
            "evidence": evidence
            or [
                {
                    "claim": "clarification requested",
                    "source_kind": "task_state",
                    "source_id": "clarification",
                }
            ],
        }
        tracer.emit(
            "node.propose_clarification",
            task_id=state["task_id"],
            reasons=clarification.get("reasons"),
            questions=questions,
        )
        return {
            "proposed_action": proposed,
            "evidence": proposed["evidence"],
            "scheduling_kind": "clarify",  # type: ignore[typeddict-unknown-key]
            "decision_reason": "asked for the missing information instead of guessing",
            "usage": tracer.usage.as_dict(),
        }

    # ------------------------------------------------------------------
    def send_scheduling_message(state: AgentState) -> dict[str, Any]:
        """Policy-gate, reserve and send an offer/clarification message.

        When the message carries options, the options are persisted *in the same
        step* that records the send as SUCCEEDED, so a later reply can only ever
        be matched against something the sender really received.
        """
        event = state.get("event") or {}
        proposed = state.get("proposed_action") or {}
        task_id = state["task_id"]
        kind = state.get("scheduling_kind", "offer")  # type: ignore[typeddict-item]
        current = store.get_task(task_id) or {}
        thread = rt.adapters.service.get_thread(policy.account_id, state["thread_id"])

        decision = check_send_reply(
            policy=policy,
            recipient=proposed.get("recipient", ""),
            body=proposed.get("body", ""),
            subject=proposed.get("subject", ""),
            original_sender=event.get("sender", ""),
            evidence=proposed.get("evidence", []),
            approved_fact_ids={f["topic"] for f in rt.knowledge.search(rt.knowledge.topics)},
            message_ids={m["message_id"] for m in thread},
            task_version_at_proposal=state["task_version"],
            current_task_version=int(current.get("task_version", state["task_version"])),
            already_replied_to_message=store.message_already_processed(
                policy.account_id, task_id, state["latest_message_id"]
            ),
        )
        tracer.emit(
            "node.enforce_policy",
            task_id=task_id,
            node="send_scheduling_message",
            allowed=decision.allowed,
            violations=decision.violations,
        )
        if not decision.allowed:
            store.add_review_item(
                policy.account_id,
                reason="policy_blocked:" + ",".join(decision.violations),
                details={"proposed": proposed, "violations": decision.violations},
                thread_id=state["thread_id"],
                task_id=task_id,
            )
            return {
                "terminal": True,
                "status": "BLOCKED",
                "policy_decision": decision.as_dict(),
                "decision_reason": "policy gate refused the scheduling message: "
                + ", ".join(decision.violations),
            }

        identity = store.action_identity(
            policy.account_id,
            task_id,
            "send_reply",
            intent_key=f"{kind}:{state['latest_message_id']}",
        )
        key, existing, outcome = store.reserve_action(
            account_id=policy.account_id,
            task_id=task_id,
            task_version=state["task_version"],
            action_kind="send_reply",
            action_slot=identity["action_slot"],
            proposal_version=identity["proposal_version"],
            payload_digest=payload_digest(proposed),
            run_id=state.get("run_id", tracer.run_id),
            quota_limit=policy.max_sends_per_hour,
        )
        tracer.emit(
            "node.reserve_action",
            task_id=task_id,
            action_key=key,
            kind=kind,
            outcome=outcome,
        )
        if outcome != "reserved":
            if outcome == "duplicate" and existing and existing.state == LedgerState.SUCCEEDED:
                return {
                    "action_key": key,
                    "terminal": True,
                    "status": "WAITING_FOR_REPLY",
                    "verified_result_refs": [existing.provider_id or ""],
                    "decision_reason": "this scheduling message was already sent; not repeating it",
                }
            return {
                "action_key": key,
                "terminal": True,
                "status": "BLOCKED",
                "decision_reason": f"scheduling message not reserved ({outcome}); nothing sent",
            }

        store.set_action_state(key, LedgerState.IN_FLIGHT)
        result = rt.adapters.send_reply(
            account_id=policy.account_id,
            thread_id=state["thread_id"],
            recipient=proposed["recipient"],
            subject=proposed["subject"],
            body=proposed["body"],
            ctx=_ctx(task_id, key),
        )
        if result.outcome != "success":
            found = rt.adapters.find_action_result(key)
            if found:
                store.set_action_state(
                    key, LedgerState.SUCCEEDED, provider_id=found["provider_id"]
                )
                result_id = found["provider_id"]
            else:
                store.set_action_state(
                    key,
                    LedgerState.FAILED
                    if result.outcome == "definitive_failure"
                    else LedgerState.UNKNOWN,
                    error_category=result.error_category,
                )
                return {
                    "action_key": key,
                    "terminal": True,
                    "status": "BLOCKED"
                    if result.outcome == "definitive_failure"
                    else "OUTCOME_UNKNOWN",
                    "decision_reason": (
                        f"scheduling message not delivered ({result.error_category});"
                        " no options recorded, nothing booked"
                    ),
                }
        else:
            result_id = result.provider_id or ""
            store.set_action_state(key, LedgerState.SUCCEEDED, provider_id=result_id)

        version = None
        if kind == "offer":
            version = store.record_offer(
                task_id=task_id,
                account_id=policy.account_id,
                thread_id=state["thread_id"],
                slots=state.get("candidate_slots") or [],  # type: ignore[typeddict-item]
                timezone_name=(state.get("scheduling_constraints") or {}).get(  # type: ignore[typeddict-item]
                    "timezone", policy.timezone
                ),
                offered_in_message_id=result_id,
            )
        tracer.emit(
            "node.send_scheduling_message",
            task_id=task_id,
            action_key=key,
            kind=kind,
            message_id=result_id,
            offer_version=version,
        )
        return {
            "action_key": key,
            "terminal": True,
            "status": "WAITING_FOR_REPLY" if kind == "offer" else "NEEDS_CLARIFICATION",
            "verified_result_refs": [result_id],
            "decision_reason": (
                f"offered {len(state.get('candidate_slots') or [])} times (offer v{version})"
                " and recorded exactly what was sent"
                if kind == "offer"
                else "asked the sender for the missing scheduling information"
            ),
        }

    # ------------------------------------------------------------------
    def book_event(state: AgentState) -> dict[str, Any]:
        """Re-check availability and create the event. No email here."""
        task_id = state["task_id"]
        selection = state.get("selection_outcome") or {}  # type: ignore[typeddict-item]
        slot = Slot(**selection["slot"])
        sched = store.get_scheduling_state(task_id) or {}
        current = store.get_task(task_id) or {}

        if sched.get("event_id"):
            return {
                "terminal": True,
                "status": "AWAITING_CONFIRMATION",
                "verified_result_refs": [f"create_event:{sched['event_id']}"],
                "decision_reason": "this task already has a calendar event; not booking twice",
            }

        # The claim is on the time range, not the id: two tasks may hold
        # different slot ids that still overlap.
        locked = store.try_lock_slot(
            policy.calendar_id,
            slot.slot_id,
            task_id,
            start_utc=slot.start_utc,
            end_utc=slot.end_utc,
            buffer_minutes=policy.buffer_minutes,
        )
        if not locked:
            tracer.emit("guardrail.slot_locked_by_other", task_id=task_id, slot=slot.slot_id)
            return {
                "replan": True,  # type: ignore[typeddict-unknown-key]

                "decision_reason": "another task is booking this time; re-planning instead of racing",
            }

        # A booking derived from an invitation this system could not read is
        # refused here, not merely discouraged upstream. The planning branch
        # already asks the sender; this gate is what makes "we never book a
        # time we had to guess" true even if some future path, or a model that
        # proposes a slot on its own, reaches the write.
        invite = dict((state.get("event") or {}).get("invite_facts") or {})
        invite_findings = [
            str(f.get("code")) for f in (invite.get("findings") or []) if f.get("code")
        ]

        ctx = _ctx(task_id)
        busy = rt.adapters.get_free_busy(slot.start_dt, slot.end_dt, ctx)
        violations = validate_slot(slot, policy, now_utc(), busy)
        violations += [f"invite_{c}" for c in invite_findings]
        offered_ids = {o["slot_id"] for o in store.all_offers(task_id)}
        decision = check_create_event(
            policy=policy,
            calendar_id=policy.calendar_id,
            attendees=[],
            slot_violations=violations,
            slot_was_offered=slot.slot_id in offered_ids,
            selection_is_ambiguous=not selection.get("resolved"),
            task_version_at_proposal=state["task_version"],
            current_task_version=int(current.get("task_version", state["task_version"])),
            already_booked_event_id=sched.get("event_id"),
        )
        tracer.emit(
            "node.enforce_policy",
            task_id=task_id,
            node="book_event",
            allowed=decision.allowed,
            violations=decision.violations,
            slot=slot.slot_id,
        )
        if not decision.allowed:
            store.release_slot_lock(policy.calendar_id, slot.slot_id, task_id)
            if "slot_conflicts_with_busy_block" in decision.violations or any(
                v.startswith("slot_conflicts") for v in decision.violations
            ):
                return {
                    "replan": True,  # type: ignore[typeddict-unknown-key]
                    "decision_reason": "the chosen time was taken while we waited; offering fresh options",
                }
            store.add_review_item(
                policy.account_id,
                reason="policy_blocked:" + ",".join(decision.violations),
                details={"slot": slot.as_dict(), "violations": decision.violations},
                thread_id=state["thread_id"],
                task_id=task_id,
            )
            return {
                "terminal": True,
                "status": "BLOCKED",
                "policy_decision": decision.as_dict(),
                "decision_reason": "policy gate refused the booking: "
                + ", ".join(decision.violations),
            }

        identity = store.action_identity(
            policy.account_id, task_id, "create_event", intent_key=f"book:{slot.slot_id}"
        )
        payload = {
            "kind": "create_event",
            "calendar_id": policy.calendar_id,
            "start_utc": slot.start_utc,
            "end_utc": slot.end_utc,
        }
        key, existing, outcome = store.reserve_action(
            account_id=policy.account_id,
            task_id=task_id,
            task_version=state["task_version"],
            action_kind="create_event",
            action_slot=identity["action_slot"],
            proposal_version=identity["proposal_version"],
            payload_digest=payload_digest(payload),
            run_id=state.get("run_id", tracer.run_id),
        )
        tracer.emit(
            "node.reserve_action",
            task_id=task_id,
            action_key=key,
            kind="create_event",
            outcome=outcome,
            existing_state=existing.state if existing else None,
        )
        if outcome == "duplicate" and existing:
            if existing.state == LedgerState.SUCCEEDED:
                store.release_slot_lock(policy.calendar_id, slot.slot_id, task_id)
                store.upsert_scheduling_state(
                    task_id=task_id,
                    account_id=policy.account_id,
                    thread_id=state["thread_id"],
                    phase="BOOKED",
                    event_id=existing.provider_id,
                )
                return {
                    "booking_key": key,  # type: ignore[typeddict-unknown-key]
                    "event_id": existing.provider_id,  # type: ignore[typeddict-unknown-key]
                    "verified_result_refs": [f"create_event:{existing.provider_id}"],
                    "decision_reason": "the event already exists for this selection; reusing it",
                }
            found = rt.adapters.find_action_result(key)
            if found:
                store.set_action_state(
                    key, LedgerState.SUCCEEDED, provider_id=found["provider_id"]
                )
                store.release_slot_lock(policy.calendar_id, slot.slot_id, task_id)
                store.upsert_scheduling_state(
                    task_id=task_id,
                    account_id=policy.account_id,
                    thread_id=state["thread_id"],
                    phase="BOOKED",
                    event_id=found["provider_id"],
                )
                return {
                    "booking_key": key,  # type: ignore[typeddict-unknown-key]
                    "event_id": found["provider_id"],  # type: ignore[typeddict-unknown-key]
                    "verified_result_refs": [f"create_event:{found['provider_id']}"],
                    "decision_reason": "reconciled an uncertain booking with the calendar; one event exists",
                }
            store.release_slot_lock(policy.calendar_id, slot.slot_id, task_id)
            return {
                "terminal": True,
                "status": "OUTCOME_UNKNOWN",
                "decision_reason": "a previous booking attempt is unresolved; not creating a second event",
            }
        if outcome not in ("reserved", "duplicate"):
            store.release_slot_lock(policy.calendar_id, slot.slot_id, task_id)
            return {
                "terminal": True,
                "status": "BLOCKED",
                "decision_reason": f"booking not reserved ({outcome}); no event created",
            }

        store.set_action_state(key, LedgerState.IN_FLIGHT)
        result = rt.adapters.create_event(
            title=f"Meeting with {(state.get('event') or {}).get('sender', '')}",
            start=slot.start_dt,
            end=slot.end_dt,
            ctx=_ctx(task_id, key),
            description="Booked by the owner's scheduling assistant from an offered option.",
            attendees=[],
        )
        tracer.emit(
            "node.book_event",
            task_id=task_id,
            action_key=key,
            slot=slot.slot_id,
            outcome=result.outcome,
            error=result.error_category,
        )

        if result.outcome == "success":
            store.set_action_state(key, LedgerState.SUCCEEDED, provider_id=result.provider_id)
            store.release_slot_lock(policy.calendar_id, slot.slot_id, task_id)
            store.upsert_scheduling_state(
                task_id=task_id,
                account_id=policy.account_id,
                thread_id=state["thread_id"],
                phase="BOOKED",
                event_id=result.provider_id,
            )
            return {
                "booking_key": key,  # type: ignore[typeddict-unknown-key]
                "event_id": result.provider_id,  # type: ignore[typeddict-unknown-key]
                "booked_slot": slot.as_dict(),  # type: ignore[typeddict-unknown-key]
                "verified_result_refs": [f"create_event:{result.provider_id}"],
                "decision_reason": "calendar event created once, for the time the sender picked",
            }

        if result.outcome == "definitive_failure":
            store.set_action_state(
                key, LedgerState.FAILED, error_category=result.error_category
            )
            store.release_slot_lock(policy.calendar_id, slot.slot_id, task_id)
            if result.error_category == "slot_conflict":
                return {
                    "replan": True,  # type: ignore[typeddict-unknown-key]
                    "decision_reason": "the chosen time was taken before we booked; offering fresh options",
                }
            return {
                "terminal": True,
                "status": "BLOCKED",
                "decision_reason": f"booking failed definitively ({result.error_category}); no event, no email",
            }

        # outcome unknown: ask the calendar before deciding anything
        found = rt.adapters.find_action_result(key)
        store.release_slot_lock(policy.calendar_id, slot.slot_id, task_id)
        if found:
            store.set_action_state(key, LedgerState.SUCCEEDED, provider_id=found["provider_id"])
            store.upsert_scheduling_state(
                task_id=task_id,
                account_id=policy.account_id,
                thread_id=state["thread_id"],
                phase="BOOKED",
                event_id=found["provider_id"],
            )
            return {
                "booking_key": key,  # type: ignore[typeddict-unknown-key]
                "event_id": found["provider_id"],  # type: ignore[typeddict-unknown-key]
                "booked_slot": slot.as_dict(),  # type: ignore[typeddict-unknown-key]
                "verified_result_refs": [f"create_event:{found['provider_id']}"],
                "decision_reason": "uncertain booking reconciled with the calendar; exactly one event exists",
            }
        store.set_action_state(key, LedgerState.UNKNOWN, error_category=result.error_category)
        return {
            "terminal": True,
            "status": "OUTCOME_UNKNOWN",
            "decision_reason": (
                "the calendar did not acknowledge the booking and no event was found;"
                " no confirmation sent, surfaced as uncertain"
            ),
        }

    # ------------------------------------------------------------------
    def send_confirmation(state: AgentState) -> dict[str, Any]:
        """Only runs after the booking row is SUCCEEDED."""
        task_id = state["task_id"]
        event = state.get("event") or {}
        booking_key = state.get("booking_key")  # type: ignore[typeddict-item]
        event_id = state.get("event_id")  # type: ignore[typeddict-item]
        booking = store.get_action(booking_key) if booking_key else None

        gate = check_confirmation_dependency(
            event_state=booking.state if booking else None,
            event_provider_id=booking.provider_id if booking else None,
        )
        tracer.emit(
            "node.enforce_policy",
            task_id=task_id,
            node="send_confirmation",
            allowed=gate.allowed,
            violations=gate.violations,
        )
        if not gate.allowed:
            return {
                "terminal": True,
                "status": "AWAITING_CONFIRMATION",
                "decision_reason": (
                    "the calendar event is not confirmed yet; the confirmation email"
                    " waits for it and is never sent first"
                ),
            }

        sched = store.get_scheduling_state(task_id) or {}
        slot_blob = state.get("booked_slot") or {}  # type: ignore[typeddict-item]
        if slot_blob:
            slot = Slot(**slot_blob)
        else:
            rows = [o for o in store.all_offers(task_id) if o["slot_id"] == sched.get("selected_slot_id")]
            slot = _slot_from_row(rows[-1]) if rows else None  # type: ignore[assignment]
        tz_name = sched.get("timezone") or policy.timezone
        booking_text = (
            f"{slot.local_label(tz_name)} (calendar event {event_id})"
            if slot
            else f"calendar event {event_id}"
        )
        body, evidence, reason = _draft_scheduling_message(
            state,
            SCHEDULING_CONFIRM.format(
                disclosure=policy.disclosure,
                booking=booking_text,
                message_id=event.get("message_id"),
                sender=event.get("sender"),
                subject=event.get("subject"),
                body=event.get("body", "")[:3000],
            ),
        )
        if not body:
            body = (
                f"Hello,\n\nYour meeting is booked for {booking_text}.\n\n"
                + policy.disclosure
            )
            reason = reason or "deterministic fallback confirmation"
        if slot and slot.local_label(tz_name) not in body:
            body = body.rstrip() + f"\n\n{slot.local_label(tz_name)}\n\n" + policy.disclosure
            tracer.emit("guardrail.confirmation_text_repaired", task_id=task_id)

        proposed = {
            "kind": "send_reply",
            "recipient": event.get("sender", ""),
            "subject": _reply_subject(event.get("subject", "")),
            "body": body,
            "reason": reason,
            "evidence": evidence
            or [
                {
                    "claim": "the meeting is booked",
                    "source_kind": "task_state",
                    "source_id": "calendar_event",
                }
            ],
        }
        current = store.get_task(task_id) or {}
        thread = rt.adapters.service.get_thread(policy.account_id, state["thread_id"])
        decision = check_send_reply(
            policy=policy,
            recipient=proposed["recipient"],
            body=proposed["body"],
            subject=proposed["subject"],
            original_sender=event.get("sender", ""),
            evidence=proposed["evidence"],
            approved_fact_ids={f["topic"] for f in rt.knowledge.search(rt.knowledge.topics)},
            message_ids={m["message_id"] for m in thread},
            task_version_at_proposal=state["task_version"],
            current_task_version=int(current.get("task_version", state["task_version"])),
            already_replied_to_message=False,
        )
        if not decision.allowed:
            store.add_review_item(
                policy.account_id,
                reason="policy_blocked_confirmation:" + ",".join(decision.violations),
                details={"proposed": proposed, "violations": decision.violations},
                thread_id=state["thread_id"],
                task_id=task_id,
            )
            return {
                "terminal": True,
                "status": "AWAITING_CONFIRMATION",
                "policy_decision": decision.as_dict(),
                "verified_result_refs": [f"create_event:{event_id}"],
                "decision_reason": (
                    "the event is booked but the confirmation text failed the policy gate ("
                    + ", ".join(decision.violations)
                    + "); the event is NOT cancelled, the message is held for review"
                ),
            }

        identity = store.action_identity(
            policy.account_id,
            task_id,
            "send_reply",
            intent_key=f"confirm:{sched.get('selected_slot_id') or event_id}",
        )
        key, existing, outcome = store.reserve_action(
            account_id=policy.account_id,
            task_id=task_id,
            task_version=state["task_version"],
            action_kind="send_reply",
            action_slot=identity["action_slot"],
            proposal_version=identity["proposal_version"],
            payload_digest=payload_digest(proposed),
            run_id=state.get("run_id", tracer.run_id),
            depends_on=booking_key,
            quota_limit=policy.max_sends_per_hour,
        )
        tracer.emit(
            "node.reserve_action",
            task_id=task_id,
            action_key=key,
            kind="confirmation",
            depends_on=booking_key,
            outcome=outcome,
        )
        if outcome == "duplicate" and existing and existing.state == LedgerState.SUCCEEDED:
            return {
                "action_key": key,
                "terminal": True,
                "status": "COMPLETED",
                "verified_result_refs": [
                    f"create_event:{event_id}",
                    existing.provider_id or "",
                ],
                "decision_reason": "booking and confirmation already exist; nothing repeated",
            }
        if outcome not in ("reserved", "duplicate"):
            return {
                "action_key": key,
                "terminal": True,
                "status": "AWAITING_CONFIRMATION",
                "verified_result_refs": [f"create_event:{event_id}"],
                "decision_reason": (
                    f"confirmation not reserved ({outcome}); the event stands and only the"
                    " message remains outstanding"
                ),
            }

        store.set_action_state(key, LedgerState.IN_FLIGHT)
        result = rt.adapters.send_reply(
            account_id=policy.account_id,
            thread_id=state["thread_id"],
            recipient=proposed["recipient"],
            subject=proposed["subject"],
            body=proposed["body"],
            ctx=_ctx(task_id, key),
        )
        tracer.emit(
            "node.send_confirmation",
            task_id=task_id,
            action_key=key,
            outcome=result.outcome,
            event_id=event_id,
        )
        if result.outcome == "success":
            store.set_action_state(key, LedgerState.SUCCEEDED, provider_id=result.provider_id)
            return {
                "action_key": key,
                "terminal": True,
                "status": "COMPLETED",
                "verified_result_refs": [
                    f"create_event:{event_id}",
                    result.provider_id or "",
                ],
                "decision_reason": (
                    "event created first, then exactly one confirmation sent for it"
                ),
            }

        found = rt.adapters.find_action_result(key)
        if found:
            store.set_action_state(key, LedgerState.SUCCEEDED, provider_id=found["provider_id"])
            return {
                "action_key": key,
                "terminal": True,
                "status": "COMPLETED",
                "verified_result_refs": [f"create_event:{event_id}", found["provider_id"]],
                "decision_reason": "uncertain confirmation reconciled; one event, one message",
            }
        store.set_action_state(
            key,
            LedgerState.FAILED
            if result.outcome == "definitive_failure"
            else LedgerState.UNKNOWN,
            error_category=result.error_category,
        )
        store.add_review_item(
            policy.account_id,
            reason="confirmation_not_delivered",
            details={
                "event_id": event_id,
                "action_key": key,
                "error": result.error_category,
            },
            thread_id=state["thread_id"],
            task_id=task_id,
        )
        return {
            "action_key": key,
            "terminal": True,
            "status": "AWAITING_CONFIRMATION",
            "verified_result_refs": [f"create_event:{event_id}"],
            "decision_reason": (
                f"the event is booked but the confirmation failed ({result.error_category});"
                " the event is kept, only the message is retried/escalated"
            ),
        }

    return {
        "load_scheduling_state": load_scheduling_state,
        "plan_scheduling": plan_scheduling,
        "propose_slots": propose_slots,
        "propose_clarification": propose_clarification,
        "send_scheduling_message": send_scheduling_message,
        "interpret_selection": interpret_selection,
        "book_event": book_event,
        "send_confirmation": send_confirmation,
    }


#: One question per kind of defect, naming the value that was actually sent.
#: "Something was wrong with your invitation" tells a sender nothing they can
#: act on; "31 April 2027 is not a real date" tells them exactly what to fix.
def _invite_questions(
    findings: list[dict[str, Any]], facts: dict[str, Any]
) -> list[str]:
    start = facts.get("dtstart_raw") or "(missing)"
    end = facts.get("dtend_raw") or "(missing)"
    out: list[str] = []
    for finding in findings:
        code = str(finding.get("code", ""))
        if code == "dtstart_impossible_date":
            out.append(
                f"The invitation you attached starts on {_human_stamp(start)}, which is not a"
                " date that exists. Could you confirm the day you meant?"
            )
        elif code == "dtend_impossible_date":
            out.append(
                f"The invitation you attached ends on {_human_stamp(end)}, which is not a date"
                " that exists. Could you confirm the end time you meant?"
            )
        elif code in ("dtstart_unparsable", "dtend_unparsable", "no_dtstart"):
            out.append(
                "I could not read the start and end times in the attached invitation"
                f" (start as written: {start}, end as written: {end})."
                " Could you give the date and time in your reply instead?"
            )
        elif code == "end_before_start":
            out.append(
                f"The attached invitation ends ({_human_stamp(end)}) before it starts"
                f" ({_human_stamp(start)}). Which of the two is right?"
            )
        elif code == "mixed_timezones":
            out.append(
                "The attached invitation gives its start in"
                f" {facts.get('dtstart_tzid')} and its end in {facts.get('dtend_tzid')},"
                " so I cannot tell how long the meeting is. Which timezone should I use?"
            )
        elif code in ("timezone_ambiguous_vs_body", "timezone_disagrees_with_body"):
            # Deliberately no "that is N hours apart": this system does not
            # convert between zones, so a gap would be an invented number —
            # and on an impossible date there is no instant to measure from.
            # Two zone names were given; only the sender knows which applies.
            out.append(
                "Your message names one timezone and the attached invitation names"
                f" another ({finding.get('detail')}). Which one should I use?"
            )
        elif code == "multiple_invitations":
            out.append(
                f"Your message has more than one calendar invitation attached"
                f" ({finding.get('detail')}), and I will not assume which one you"
                " meant. Which invitation should I work from?"
            )
        else:
            out.append(
                f"I could not use the attached invitation ({code}:"
                f" {finding.get('detail')}). Could you confirm the exact date and start time?"
            )
    # Preserve order, drop repeats: two findings can ask the same question.
    seen: set[str] = set()
    unique = [q for q in out if not (q in seen or seen.add(q))]
    return unique


def _human_stamp(raw: str) -> str:
    """Show an iCalendar stamp the way a person wrote it, without repairing it.

    `20270431T140000` is printed as `2027-04-31 14:00`, which is deliberately
    still an impossible date: the point is to quote what arrived, not to make
    it look valid.
    """
    m = re.match(r"^(\d{4})(\d{2})(\d{2})(?:T(\d{2})(\d{2}))?", raw or "")
    if not m:
        return raw or "(missing)"
    y, mo, d, hh, mi = m.groups()
    stamp = f"{y}-{mo}-{d}"
    return f"{stamp} {hh}:{mi}" if hh else stamp


_TIME_RE = re.compile(r"\b([01]?\d|2[0-3])[:.]([0-5]\d)\s*(am|pm|AM|PM)?\b")


def _has_foreign_times(body: str, labels: list[str]) -> bool:
    """True when the draft contains a clock time that is not an approved one.

    The approved labels are removed first; whatever clock time is left was
    invented by the model. Such a draft is thrown away rather than patched,
    because appending the correct list to text that names a different hour
    would send the reader two different answers.
    """
    residue = body
    for label in labels:
        residue = residue.replace(label, " ")
    allowed: set[tuple[str, str]] = set()
    for label in labels:
        for m in _TIME_RE.finditer(label):
            allowed.add((m.group(1).lstrip("0") or "0", m.group(2)))
    for m in _TIME_RE.finditer(residue):
        if (m.group(1).lstrip("0") or "0", m.group(2)) not in allowed:
            return True
    return False


def _canonical_offer_body(options: str, disclosure: str) -> str:
    """A plain, fully grounded offer used when the drafted prose is untrustworthy."""
    return (
        "Hello,\n\n"
        "Here are the times that work on our side:\n\n"
        f"{options}\n\n"
        "Just reply with the option you prefer and I will send a calendar invitation.\n\n"
        f"{disclosure}"
    )


def _quotes_offer(reply_body: str, offer_row: dict[str, Any]) -> bool:

    """True when the reply visibly quotes an older offered time.

    Used to avoid binding an ordinal phrase to the newest proposal when the
    sender is plainly answering an earlier message.
    """
    start = offer_row.get("start_utc") or ""
    if not start:
        return False
    try:
        dt = datetime.fromisoformat(start)
    except ValueError:
        return False
    stamps = {
        dt.strftime("%Y-%m-%d"),
        dt.strftime("%d %B %Y"),
        dt.strftime("%d %b %Y"),
    }
    return any(s and s in reply_body for s in stamps)


def _reply_subject(subject: str) -> str:
    s = (subject or "(no subject)").strip()
    return s if s.lower().startswith("re:") else f"Re: {s}"


def _received_at(event: dict[str, Any], fallback: datetime) -> datetime:
    """When the message arrived, as a UTC datetime.

    The transport records this; it is not sender-controlled prose. If it is
    missing or unreadable we fall back to the current run rather than invent a
    time, and `parse_constraints` records that fallback in its notes so the
    weaker anchoring is visible rather than silent.
    """
    raw = event.get("received_at") or event.get("timestamp") or ""
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=UTC)
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return fallback
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)

