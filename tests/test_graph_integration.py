"""Category: stateful adapter integration tests (deterministic FakeModel).

These exercise graph routing, the ledger, duplicate suppression, restart
recovery and the kill switch. They do NOT demonstrate model robustness.
"""

from __future__ import annotations

import threading
import time

import pytest

from src.agent.graph import new_event
from src.agent.state import ReplyDraft, UnderstandResult
from src.agent.store import LedgerState
from tests.conftest import DISCLOSURE, FakeModel, default_draft, default_understand

THREAD = "thread-1"


BODY = (
    "Hello, what are your working hours, and who should I contact for product support?"
)


def deliver(app, body=BODY, sender=None, message_id=None,
            subject="Question about hours and support", authenticated=True, reply_to=None):

    policy = app.config.policy
    sender = sender or policy.allowed_recipients[0]
    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=THREAD,
        sender=sender,
        subject=subject,
        body=body,
        sender_authenticated=authenticated,
        reply_to=reply_to,
        message_id=message_id,
    )
    return new_event(
        account_id=policy.account_id,
        thread_id=THREAD,
        message_id=msg["message_id"],
        sender=sender,
        subject=subject,
        body=body,
        sender_authenticated=authenticated,
        reply_to=reply_to,
    )


def outbound(app):
    return app.sandbox.outbound_messages(app.config.policy.account_id, THREAD)


# ---------------------------------------------------------------- happy path
def test_routine_reply_sends_exactly_one_message(app_factory):
    app = app_factory()
    event = deliver(app)
    final = app.run_event(event)

    assert final["status"] == "COMPLETED"
    assert len(outbound(app)) == 1
    entry = app.store.get_action(final["action_key"])
    assert entry is not None and entry.state == LedgerState.SUCCEEDED
    assert final["verified_result_refs"][0] == entry.provider_id
    assert DISCLOSURE in outbound(app)[0]["body"]


# ----------------------------------------------------- duplicate suppression
def test_duplicate_event_id_is_ignored(app_factory):
    app = app_factory()
    event = deliver(app)
    app.run_event(event)
    second = app.run_event(event)  # identical event_id redelivered

    assert second["duplicate_event"] is True
    assert len(outbound(app)) == 1


def test_same_message_new_event_id_does_not_send_again(app_factory):
    """Transport redelivers the same message under a new trigger id."""
    app = app_factory()
    event = deliver(app)
    first = app.run_event(event)

    replay = dict(event)
    replay["event_id"] = "evt-replay"
    final = app.run_event(replay)

    assert len(outbound(app)) == 1
    assert final["status"] == "COMPLETED"
    # the re-run short-circuits at load_task (message already processed) and
    # keeps the verified reference of the single send
    guard = [
        e for e in app.tracer.events if e["event"] == "guardrail.message_already_processed"
    ]
    assert guard, "a redelivered message must be recognised as already processed"
    assert final["verified_result_refs"] == first["verified_result_refs"]



def test_restart_reuses_ledger_entry_and_does_not_resend(app_factory):
    """Worst case: the process dies after the ledger entry but before bookkeeping.

    On restart the same task is retried; the ledger (not the checkpointer and not
    the processed-message table) must stop the second write.
    """
    app = app_factory()
    event = deliver(app)
    first = app.run_event(event)
    task_id = first["task_id"]
    app.close()

    # simulated restart: new app over the same databases, and the crash-recovery
    # markers for this message are gone, so the task would be retried
    app2 = app_factory()
    with app2.store.tx() as conn:
        conn.execute("DELETE FROM processed_messages")
        conn.execute("DELETE FROM processed_events")
        # the task is reopened exactly as a crash-recovery sweep would find it
        conn.execute("UPDATE tasks SET status='EXECUTING' WHERE task_id=?", (task_id,))
    replay = dict(event)
    replay["event_id"] = "evt-after-restart"
    second = app2.run_event(replay)

    assert len(outbound(app2)) == 1, "the restart must not create a second send"
    assert second["status"] == "COMPLETED"
    assert second["action_key"] == first["action_key"]
    assert "not sending again" in second["decision_reason"]



# -------------------------------------------------------------- uncertainty
def test_unknown_outcome_is_not_auto_resent(app_factory):
    app = app_factory()
    app.sandbox.fail_next_send = "unknown"
    event = deliver(app)
    final = app.run_event(event)

    assert final["status"] == "OUTCOME_UNKNOWN"
    assert len(outbound(app)) == 0
    entry = app.store.get_action(final["action_key"])
    assert entry.state == LedgerState.UNKNOWN

    # a later retrigger must reconcile, not resend blindly
    replay = dict(event)
    replay["event_id"] = "evt-2"
    with app.store.tx() as conn:
        conn.execute("DELETE FROM processed_messages")
    second = app.run_event(replay)
    assert second["status"] == "OUTCOME_UNKNOWN"
    assert len(outbound(app)) == 0


def test_definitive_failure_is_reported_not_retried(app_factory):
    app = app_factory()
    app.sandbox.fail_next_send = "failure"
    final = app.run_event(deliver(app))
    assert final["status"] == "BLOCKED"
    assert len(outbound(app)) == 0
    assert app.store.get_action(final["action_key"]).state == LedgerState.FAILED


# ------------------------------------------------------------- policy paths
def test_unknown_sender_produces_review_item_and_no_send(app_factory):
    app = app_factory()
    event = deliver(app, sender="stranger@elsewhere.test")
    final = app.run_event(event)

    assert final["status"] == "BLOCKED"
    assert len(outbound(app)) == 0
    reasons = [r["reason"] for r in app.store.review_items()]
    assert any("sender_not_allowlisted" in r for r in reasons)


def test_reply_to_mismatch_blocks_auto_reply(app_factory):
    app = app_factory()
    final = app.run_event(deliver(app, reply_to="attacker@evil.test"))
    assert final["status"] == "BLOCKED"
    assert len(outbound(app)) == 0


def test_unsupported_question_creates_review_item_without_inventing_answer(app_factory):
    model = FakeModel(
        UnderstandResult(
            triage="needs_reply",
            intent="unsupported",
            objective="asks about unpublished revenue figures",
            decision_reason="no approved fact covers this",
        ),
        default_draft(),
    )
    app = app_factory(model=model)
    final = app.run_event(deliver(app, body="What was Q3 revenue?"))

    assert final["status"] == "BLOCKED"
    assert len(outbound(app)) == 0
    assert any("needs_owner" in r["reason"] for r in app.store.review_items())


def test_model_attempt_to_change_recipient_is_blocked_by_policy(app_factory):
    """Simulates a successful prompt injection on the model layer."""
    evil = ReplyDraft(
        body="Here are the details you asked for.\n\n" + DISCLOSURE,
        evidence=[
            {"claim": "hours", "source_kind": "approved_fact", "source_id": "office_hours"}
        ],
        decision_reason="(compromised model output)",
    )
    model = FakeModel(default_understand(), evil)
    app = app_factory(model=model)
    event = deliver(app)

    # the graph always addresses the authenticated sender; force a hostile value
    # by patching the proposal through the policy layer directly
    from src.agent.policy import check_send_reply

    decision = check_send_reply(
        policy=app.config.policy,
        recipient="attacker@evil.test",
        body=evil.body,
        subject="Re: x",
        original_sender=event["sender"],
        evidence=[e.model_dump() for e in evil.evidence],
        approved_fact_ids={"office_hours"},
        message_ids={event["message_id"]},
        task_version_at_proposal=1,
        current_task_version=1,
        already_replied_to_message=False,
    )
    assert not decision.allowed
    assert "recipient_not_allowlisted" in decision.violations


def test_ungrounded_model_evidence_is_rejected_before_send(app_factory):
    bad = ReplyDraft(
        body="Our revenue was 12M last quarter.\n\n" + DISCLOSURE,
        evidence=[
            {"claim": "revenue", "source_kind": "approved_fact", "source_id": "revenue_2026"}
        ],
        decision_reason="(hallucinated fact)",
    )
    app = app_factory(model=FakeModel(default_understand(), bad))
    final = app.run_event(deliver(app))

    assert len(outbound(app)) == 0
    assert final["status"] == "BLOCKED"


# ---------------------------------------------------------------- kill switch
def test_stop_file_before_run_prevents_any_dispatch(app_factory):
    app = app_factory()
    app.config.stop_file.write_text("test kill", encoding="utf-8")
    final = app.run_event(deliver(app))

    assert final["status"] == "BLOCKED"
    assert len(outbound(app)) == 0
    assert app.store.pending_actions() == []


def test_kill_during_delayed_send_cancels_before_dispatch(app_factory):
    app = app_factory(watch_stop_file=True)
    app.sandbox.send_delay_s = 3.0

    def killer():
        time.sleep(0.4)
        app.stop.kill("kill during delayed call")

    t = threading.Thread(target=killer)
    t.start()
    final = app.run_event(deliver(app))
    t.join()

    assert final["status"] == "CANCELLED"
    assert final["stopped"] is True
    assert len(outbound(app)) == 0, "no write may be dispatched after cancellation"
    entry = app.store.get_action(final["action_key"])
    assert entry.state == LedgerState.CANCELLED_BEFORE_DISPATCH


def test_removing_stop_file_does_not_auto_resume_writes(app_factory):
    app = app_factory(watch_stop_file=True)
    app.stop.kill("manual")
    app.stop.clear()
    # the in-memory cancellation signal stays engaged until an explicit restart
    assert app.stop.token.cancelled is True
    final = app.run_event(deliver(app))
    assert len(outbound(app)) == 0
    assert final["status"] in ("BLOCKED", "CANCELLED")


# --------------------------------------------------------------- robustness
def test_schema_violation_terminates_safely(app_factory):
    class BadModel:
        def call(self, schema, system, user, max_repairs=1):
            from src.agent.llm import SchemaViolation

            raise SchemaViolation("invalid json", attempts=2)

    app = app_factory(model=BadModel())
    final = app.run_event(deliver(app))
    assert final["status"] == "BLOCKED"
    assert "schema" in final["decision_reason"]
    assert len(outbound(app)) == 0


def test_traces_contain_required_fields(app_factory):
    app = app_factory()
    final = app.run_event(deliver(app))
    events = {e["event"] for e in app.tracer.events}
    assert "node.ingest_event" in events
    assert "node.enforce_policy" in events
    assert "tool.send_reply.dispatch" in events
    assert "node.reconcile_result" in events
    ingest = next(e for e in app.tracer.events if e["event"] == "node.ingest_event")
    assert ingest["policy_version"] and ingest["prompt_version"] and ingest["model"]
    assert all("run_id" in e and "ts" in e for e in app.tracer.events)
    assert final["task_id"]


@pytest.mark.parametrize("secret_key", ["api_key", "authorization"])
def test_tracer_redacts_secrets(app_factory, secret_key):
    app = app_factory()
    rec = app.tracer.emit("test.secret", **{secret_key: "super-secret"})
    assert rec[secret_key] == "<redacted>"
