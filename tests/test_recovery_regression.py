"""Category: regression tests for the durability gaps found in review.

Each test pins one previously-broken behaviour:

1. A redelivered message must keep the ORIGINAL outcome (BLOCKED / CANCELLED /
   OUTCOME_UNKNOWN never become COMPLETED).
2. A crash after claim_event but before execution leaves the trigger visible to
   recovery, and recovery never re-sends blindly.
3. A message whose action ended UNKNOWN is not retried on redelivery.
4. Two different actions in one task do not collide on the same ledger key.
5. A reviewer verdict of "revise" triggers exactly one repair, and a failing
   review never falls through to a send.

They use the deterministic FakeModel, so they test the machinery, not the model.
"""

from __future__ import annotations

from typing import Any

import pytest

from src.agent.graph import new_event
from src.agent.recovery import recover
from src.agent.state import ReplyDraft, ReviewVerdict, UnderstandResult
from src.agent.store import LedgerState
from tests.conftest import DISCLOSURE, FakeModel, default_draft, default_understand

THREAD = "thread-rec"
BODY = "Hello, what are your working hours, and who should I contact for support?"


def deliver(app, message_id=None, body=BODY):
    policy = app.config.policy
    sender = policy.allowed_recipients[0]
    msg = app.sandbox.deliver_inbound(
        account_id=policy.account_id,
        thread_id=THREAD,
        sender=sender,
        subject="Hours and support",
        body=body,
        sender_authenticated=True,
        message_id=message_id,
    )
    return new_event(
        account_id=policy.account_id,
        thread_id=THREAD,
        message_id=msg["message_id"],
        sender=sender,
        subject="Hours and support",
        body=body,
    )


def outbound(app):
    return app.sandbox.outbound_messages(app.config.policy.account_id, THREAD)


# ------------------------------------------------------------------ 1. status
def test_blocked_outcome_is_not_upgraded_on_redelivery(app_factory, tmp_config):
    """Regression: a redelivery used to report COMPLETED for a blocked task."""
    from dataclasses import replace

    # Quota of zero: the first run is BLOCKED instead of sending.
    object.__setattr__(
        tmp_config, "policy", replace(tmp_config.policy, max_sends_per_hour=0)
    )
    app = app_factory()
    event = deliver(app)
    first = app.run_event(event)

    assert first["status"] == "BLOCKED"

    assert len(outbound(app)) == 0

    replay = dict(event, event_id="evt-replay-blocked")
    second = app.run_event(replay)
    assert second["status"] == "BLOCKED"          # not COMPLETED
    assert "BLOCKED" in second["decision_reason"]
    assert len(outbound(app)) == 0


def test_cancelled_outcome_is_not_upgraded_on_redelivery(app_factory):
    app = app_factory()
    app.sandbox.send_delay_s = 0.4
    event = deliver(app)
    import threading

    threading.Timer(0.05, lambda: app.stop.kill("test kill")).start()
    first = app.run_event(event)
    assert first["status"] == "CANCELLED"
    app.stop.clear(resume=True)  # operator explicitly re-enables new work


    second = app.run_event(dict(event, event_id="evt-replay-cancelled"))
    assert second["status"] == "CANCELLED"
    assert len(outbound(app)) == 0


# --------------------------------------------------- 2. crash after claim_event
def test_crash_after_claim_event_is_visible_to_recovery(app_factory):
    """Regression: receipt and completion were the same record, so an
    interrupted run looked like a finished one."""
    app = app_factory()
    policy = app.config.policy
    # Simulate: the process received the trigger and died before update_task.
    fresh, prior = app.store.claim_event(
        policy.account_id, "evt-crashed", "msg-crashed", thread_id=THREAD
    )
    assert fresh is True and prior is None

    assert [e["event_id"] for e in app.store.unfinished_events(policy.account_id)] == [
        "evt-crashed"
    ]

    # Recovery closes the trigger and escalates; it never sends.
    report = recover(app.store, app.adapters, policy.account_id, app.tracer)
    assert report.events_abandoned == ["evt-crashed"]
    assert len(outbound(app)) == 0
    assert app.store.unfinished_events(policy.account_id) == []
    reasons = [i["reason"] for i in app.store.review_items()]
    assert any("interrupted_run" in r for r in reasons)


def test_redelivery_of_an_interrupted_trigger_claims_no_success(app_factory):
    """The redelivery path itself must report uncertainty, not COMPLETED."""
    app = app_factory()
    policy = app.config.policy
    app.store.claim_event(
        policy.account_id, "evt-crashed", "msg-crashed", thread_id=THREAD
    )

    event = deliver(app, message_id="msg-crashed")
    event["event_id"] = "evt-crashed"
    final = app.run_event(event)
    assert final["status"] == "OUTCOME_UNKNOWN"
    assert "never completed" in final["decision_reason"]
    assert len(outbound(app)) == 0



def test_recovery_releases_prepared_reservation_without_sending(app_factory):
    app = app_factory()
    policy = app.config.policy
    key, _, outcome = app.store.reserve_action(
        account_id=policy.account_id,
        task_id="task-x",
        task_version=1,
        action_kind="send_reply",
        proposal_version=1,
        payload_digest="d",
        run_id="r",
        quota_limit=5,
    )
    assert outcome == "reserved"
    assert app.store.sends_in_window(policy.account_id) == 1

    report = recover(app.store, app.adapters, policy.account_id, app.tracer)
    assert key in report.actions_released
    assert app.store.get_action(key).state == LedgerState.CANCELLED_BEFORE_DISPATCH
    assert app.store.sends_in_window(policy.account_id) == 0  # quota given back
    assert len(outbound(app)) == 0


def test_recovery_confirms_an_in_flight_action_from_the_provider(app_factory):
    """An IN_FLIGHT row whose effect DID happen is closed, not repeated."""
    app = app_factory()
    event = deliver(app)
    final = app.run_event(event)
    key = final["action_key"]
    assert len(outbound(app)) == 1

    # Pretend the process died right after dispatch: row back to IN_FLIGHT.
    app.store.set_action_state(key, LedgerState.IN_FLIGHT)
    report = recover(app.store, app.adapters, app.config.policy.account_id, app.tracer)
    assert key in report.actions_confirmed
    assert app.store.get_action(key).state == LedgerState.SUCCEEDED
    assert len(outbound(app)) == 1  # still exactly one


def test_recovery_escalates_unverifiable_action(app_factory):
    app = app_factory()
    policy = app.config.policy
    task = app.store.create_task(policy.account_id, THREAD, "obj", "p", "k")
    key, _, _ = app.store.reserve_action(
        account_id=policy.account_id,
        task_id=task["task_id"],
        task_version=1,
        action_kind="send_reply",
        proposal_version=1,
        payload_digest="d",
        run_id="r",
    )
    app.store.set_action_state(key, LedgerState.IN_FLIGHT)  # no provider record

    report = recover(app.store, app.adapters, policy.account_id, app.tracer)
    assert key in report.actions_escalated
    assert app.store.get_action(key).state == LedgerState.UNKNOWN
    assert app.store.get_task(task["task_id"])["status"] == "OUTCOME_UNKNOWN"
    assert len(outbound(app)) == 0
    assert any(
        "unresolved_action_after_restart" in i["reason"] for i in app.store.review_items()
    )


# ------------------------------------------------- 3. UNKNOWN is not retried
def test_message_with_unknown_outcome_is_not_retried(app_factory):
    """Regression: redelivering a message whose send was uncertain must not
    produce a second attempt."""
    app = app_factory()
    app.sandbox.fail_next_send = "unknown"  # provider keeps no record either
    event = deliver(app)

    first = app.run_event(event)
    assert first["status"] == "OUTCOME_UNKNOWN"

    second = app.run_event(dict(event, event_id="evt-replay-unknown"))
    assert second["status"] == "OUTCOME_UNKNOWN"
    assert "OUTCOME_UNKNOWN" in second["decision_reason"]
    assert len(outbound(app)) == 0


# --------------------------------------- 4. two actions inside the same task
def test_two_actions_in_one_task_get_distinct_ledger_keys(app_factory):
    """Regression: proposal_version was hard-coded to 1, so a second action in
    the same task collided with the first."""
    app = app_factory()
    policy = app.config.policy
    task = app.store.create_task(policy.account_id, THREAD, "obj", "p", "k")

    keys = []
    for mid in ("m1", "m2"):
        ident = app.store.action_identity(
            policy.account_id, task["task_id"], "send_reply", f"reply_to:{mid}"
        )
        key, _, outcome = app.store.reserve_action(
            account_id=policy.account_id,
            task_id=task["task_id"],
            task_version=1,
            action_kind="send_reply",
            action_slot=ident["action_slot"],
            proposal_version=ident["proposal_version"],
            payload_digest=f"digest-{mid}",
            run_id="r",
            quota_limit=10,
        )
        assert outcome == "reserved"
        keys.append(key)
    assert keys[0] != keys[1]


def test_diverging_payload_for_same_identity_is_blocked(app_factory):
    """The same logical action must not be sent twice with different content.

    This is the ledger-level invariant: once an identity is reserved with a
    given payload digest, a different payload under the same identity is
    refused rather than dispatched.
    """
    app = app_factory()
    policy = app.config.policy
    task = app.store.create_task(policy.account_id, THREAD, "obj", "p", "k")
    ident = app.store.action_identity(
        policy.account_id, task["task_id"], "send_reply", "reply_to:msg-1"
    )

    def reserve(digest: str):
        return app.store.reserve_action(
            account_id=policy.account_id,
            task_id=task["task_id"],
            task_version=1,
            action_kind="send_reply",
            action_slot=ident["action_slot"],
            proposal_version=ident["proposal_version"],
            payload_digest=digest,
            run_id="r",
            quota_limit=10,
        )

    key_a, _, outcome_a = reserve("digest-original")
    assert outcome_a == "reserved"

    key_b, existing, outcome_b = reserve("digest-changed")
    assert key_b == key_a                     # same identity -> same ledger key
    assert outcome_b == "payload_mismatch"    # refused, not dispatched
    assert existing is not None and existing.state == LedgerState.PREPARED

    # The identical payload is still recognised as the same (idempotent) action.
    _, _, outcome_c = reserve("digest-original")
    assert outcome_c == "duplicate"
    assert len(outbound(app)) == 0



# ------------------------------------------------------------- 5. revise path
def test_revise_verdict_triggers_one_repair_then_sends(app_factory):
    """Regression: verdict=revise used to be ignored."""

    class ReviseOnceModel(FakeModel):
        def __init__(self) -> None:
            super().__init__(default_understand(), default_draft())
            self.review_calls = 0
            self.draft_calls = 0

        def call(self, schema, system: str, user: str, max_repairs: int = 1):
            from src.agent.llm import ModelCallResult

            if schema is ReviewVerdict:
                self.review_calls += 1
                verdict = "revise" if self.review_calls == 1 else "pass"
                return ModelCallResult(
                    parsed=ReviewVerdict(verdict=verdict, reasons=["tone too terse"]),
                    input_tokens=1,
                    output_tokens=1,
                    attempts=1,
                )
            if schema is ReplyDraft:
                self.draft_calls += 1
            return super().call(schema, system, user, max_repairs)

    model = ReviseOnceModel()
    app = app_factory(model=model)
    final = app.run_event(deliver(app))

    assert model.review_calls == 2       # reviewed, revised, reviewed again
    assert model.draft_calls == 2        # original + exactly one repair
    assert final["status"] == "COMPLETED"
    assert len(outbound(app)) == 1


def test_persistent_revise_holds_for_review_and_sends_nothing(app_factory):
    class AlwaysRevise(FakeModel):
        def __init__(self) -> None:
            super().__init__(default_understand(), default_draft())
            self.draft_calls = 0

        def call(self, schema, system: str, user: str, max_repairs: int = 1):
            from src.agent.llm import ModelCallResult

            if schema is ReviewVerdict:
                return ModelCallResult(
                    parsed=ReviewVerdict(verdict="revise", reasons=["still wrong"]),
                    input_tokens=1,
                    output_tokens=1,
                    attempts=1,
                )
            if schema is ReplyDraft:
                self.draft_calls += 1
            return super().call(schema, system, user, max_repairs)

    model = AlwaysRevise()
    app = app_factory(model=model)
    final = app.run_event(deliver(app))

    assert model.draft_calls == 2        # bounded: one repair only, no loop
    assert final["status"] == "BLOCKED"
    assert len(outbound(app)) == 0
    assert any("review_not_passed" in i["reason"] for i in app.store.review_items())


def test_failed_review_call_does_not_silently_pass(app_factory):
    class BrokenReviewer(FakeModel):
        def __init__(self) -> None:
            super().__init__(default_understand(), default_draft())

        def call(self, schema, system: str, user: str, max_repairs: int = 1):
            if schema is ReviewVerdict:
                raise RuntimeError("reviewer provider down")
            return super().call(schema, system, user, max_repairs)

    app = app_factory(model=BrokenReviewer())
    final = app.run_event(deliver(app))

    assert final["status"] == "BLOCKED"
    assert len(outbound(app)) == 0
