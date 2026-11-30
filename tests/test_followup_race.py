"""The race the earlier tests could not reach: a reply arriving mid-dispatch.

Every other follow-up test moves time, not threads. They can prove "a reply
that was already recorded suppresses the nudge", which is the easy half. The
dangerous half is narrower: the sweeper has claimed the row, read the mailbox,
found silence, and is *between* that check and the provider call when the
reply lands. In production that window is milliseconds wide and will be hit;
in a test it has to be opened deliberately.

Two interleavings are forced here, at the two instants that matter:

1. the reply is recorded **before** the sweeper's final re-read — the re-read
   must see the withdrawal and refuse to send;
2. the reply is recorded **after** the sweeper has committed (it is already
   inside the provider call) — then the nudge legitimately goes out, and the
   system must say so plainly rather than pretending it was suppressed.

Both are correct. What would be incorrect, and what these tests exist to
forbid, is a nudge that is dispatched *after* the agent has already accepted
the reply, or a cancelled row that nevertheless produces a message.
"""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.agent.config import RuntimeConfig
from src.agent.followup import FollowUpSweeper, cancel_followups, schedule_followup
from src.agent.store import LedgerState, Store
from src.agent.tools import SandboxAdapters
from src.sandbox.service import SandboxService

UTC = timezone.utc
TUESDAY_10 = datetime(2026, 3, 3, 8, 0, tzinfo=UTC)


class Rig:
    """A sweeper whose dispatch can be paused at an exact instruction."""

    def __init__(self, tmp_path: Path, cfg: RuntimeConfig) -> None:
        self.cfg = cfg
        self.store = Store(tmp_path / "agent.db")
        self.sandbox = SandboxService(tmp_path / "sandbox.db")
        self.adapters = SandboxAdapters(self.sandbox, cfg)
        self.sweeper = FollowUpSweeper(
            self.store, cfg, self.adapters, worker_id="worker-race"
        )

    def waiting_task(self) -> dict:
        task = self.store.create_task(
            self.cfg.policy.account_id,
            "thread-race",
            objective="Intro call",
            policy_version=self.cfg.policy.policy_version,
            knowledge_version="facts-v0",
            deadline=(TUESDAY_10 + timedelta(days=7)).isoformat(timespec="seconds"),
        )
        self.store.update_task(task["task_id"], status="WAITING_FOR_REPLY")
        return task

    def schedule(self, task: dict):
        return schedule_followup(
            store=self.store,
            cfg=self.cfg,
            task_id=task["task_id"],
            thread_id="thread-race",
            recipient=self.cfg.policy.allowed_recipients[0],
            task_version=int(task["task_version"]),
            status="WAITING_FOR_REPLY",
            now=TUESDAY_10,
        )

    def outbound(self) -> list[dict]:
        return self.sandbox.outbound_messages(self.cfg.policy.account_id, "thread-race")

    def close(self) -> None:
        self.store.close()
        self.sandbox.close()


@pytest.fixture()
def rig(tmp_path: Path, tmp_config: RuntimeConfig):
    r = Rig(tmp_path, tmp_config)
    yield r
    r.close()


def test_reply_landing_just_before_the_final_check_stops_the_nudge(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel at the last possible instant: the pre-dispatch re-read catches it.

    The reply is injected from *inside* `get_work`, i.e. at the exact moment
    the sweeper reaches for the row's current state. Anything written a
    microsecond earlier must be visible to that read; this asserts it is.
    """
    task = rig.waiting_task()
    plan = rig.schedule(task)
    due = plan.due_at + timedelta(minutes=1)

    real_get_work = rig.store.get_work
    fired: list[str] = []

    def get_work_with_a_reply_arriving(work_id: str):
        if not fired:
            fired.append(work_id)
            # The inbound reply is processed here — the graph's acceptance path
            # withdraws the follow-up before the sweeper reads the row.
            rig.sandbox.deliver_inbound(
                account_id=rig.cfg.policy.account_id,
                thread_id="thread-race",
                sender=rig.cfg.policy.allowed_recipients[0],
                subject="Re: Intro call",
                body="Tuesday works, thanks!",
            )
            cancel_followups(rig.store, task["task_id"], "inbound_message_received")
        return real_get_work(work_id)

    monkeypatch.setattr(rig.store, "get_work", get_work_with_a_reply_arriving)

    report = rig.sweeper.sweep(now=due)

    assert fired, "the interposed reply never ran; the test proved nothing"
    assert report.sent == 0, report.as_dict()
    assert rig.outbound() == [], "a nudge was sent after the reply was accepted"

    row = real_get_work(plan.work_id)
    assert row["state"] == "CANCELLED"
    assert "inbound_message_received" in (row["cancel_reason"] or "")

    # And the reservation is rolled back, not left looking half-done: the quota
    # slot returns, so a withdrawn nudge costs the account nothing.
    detail = report.details[0]
    assert detail["outcome"] == "suppressed"
    assert any("work_withdrawn" in v for v in detail["violations"])
    assert rig.store.sends_in_window(rig.cfg.policy.account_id) == 0


def test_reply_landing_after_commit_is_reported_as_sent_not_hidden(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the gate, the nudge goes — and the report says so.

    This is the other side of the boundary and it is deliberately *not* treated
    as a failure. Once the message is being handed to the provider there is no
    honest way to unsend it, so the only correct behaviour is to complete the
    send and record it. A system that reported "suppressed" here would be
    lying about a message sitting in someone's inbox.
    """
    task = rig.waiting_task()
    plan = rig.schedule(task)
    due = plan.due_at + timedelta(minutes=1)

    real_send = rig.adapters.send_reply
    order: list[str] = []

    def send_with_a_reply_arriving(**kwargs):
        # We are already committed: IN_FLIGHT is written, the provider call is
        # under way. The reply arrives now.
        rig.sandbox.deliver_inbound(
            account_id=rig.cfg.policy.account_id,
            thread_id="thread-race",
            sender=rig.cfg.policy.allowed_recipients[0],
            subject="Re: Intro call",
            body="Just saw this — Tuesday works.",
        )
        cancel_followups(rig.store, task["task_id"], "inbound_message_received")
        order.append("reply")
        result = real_send(**kwargs)
        order.append("sent")
        return result

    monkeypatch.setattr(rig.adapters, "send_reply", send_with_a_reply_arriving)

    report = rig.sweeper.sweep(now=due)

    assert order == ["reply", "sent"]
    assert report.sent == 1, report.as_dict()
    assert len(rig.outbound()) == 1
    # The ledger records a real send; the work row is DONE, not CANCELLED.
    assert rig.store.get_work(plan.work_id)["state"] == "DONE"


def test_the_gate_is_not_held_across_the_provider_call(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hung mail server must not block an inbound reply from being recorded.

    The pre-dispatch check is serialized against cancellation, which is only
    safe if that serialization ends before the network does. Here the provider
    call blocks until another thread has taken the same task gate; if the
    sweeper still held it, this test would deadlock and time out rather than
    fail cleanly — so the assertion is on the other thread finishing promptly.
    """
    task = rig.waiting_task()
    plan = rig.schedule(task)
    due = plan.due_at + timedelta(minutes=1)

    other_thread_done = threading.Event()
    real_send = rig.adapters.send_reply

    def send_that_blocks_until_cancel_runs(**kwargs):
        def competing_cancel() -> None:
            # Needs the same per-task gate the sweeper used a moment ago.
            cancel_followups(rig.store, task["task_id"], "inbound_message_received")
            other_thread_done.set()

        worker = threading.Thread(target=competing_cancel)
        worker.start()
        # If the gate were still held here, this would never be set.
        assert other_thread_done.wait(timeout=5), (
            "cancellation blocked behind the provider call: the task gate is "
            "being held across the network"
        )
        worker.join(timeout=5)
        return real_send(**kwargs)

    monkeypatch.setattr(rig.adapters, "send_reply", send_that_blocks_until_cancel_runs)

    report = rig.sweeper.sweep(now=due)
    assert other_thread_done.is_set()
    assert report.sent == 1, report.as_dict()


def test_an_interrupted_dispatch_is_unknown_not_assumed_safe(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When the provider cannot say, the agent says "unknown" — and stops.

    The tempting shortcut is to treat an exception as proof that nothing was
    sent, mark the action CANCELLED_BEFORE_DISPATCH, and let a later run try
    again. That is precisely how one nudge becomes two. The adapter here can
    neither find the message nor prove it never left, so the only defensible
    record is UNKNOWN, with a human asked to look.
    """
    task = rig.waiting_task()
    plan = rig.schedule(task)
    due = plan.due_at + timedelta(minutes=1)

    def send_that_dies_mid_call(**kwargs):
        # Mark the attempt the way a real provider call would have, then fail:
        # the bytes may or may not have gone out.
        rig.sandbox._dispatch_attempts.add(kwargs["ctx"].action_key)
        raise TimeoutError("connection reset after request was written")

    monkeypatch.setattr(rig.adapters, "send_reply", send_that_dies_mid_call)

    report = rig.sweeper.sweep(now=due)
    assert report.sent == 0

    keys = [e for e in rig.store.pending_actions() if e.task_id == task["task_id"]]
    assert keys, "the action vanished instead of being recorded as uncertain"
    assert keys[0].state == LedgerState.UNKNOWN, keys[0].state

    # Uncertainty is surfaced, not swallowed...
    reasons = [i["reason"] for i in rig.store.review_items(rig.cfg.policy.account_id)]
    assert "followup_delivery_uncertain" in reasons

    # ...and no later sweep quietly retries it.
    again = rig.sweeper.sweep(now=due + timedelta(hours=1))
    assert again.sent == 0
    assert rig.outbound() == []


def test_a_provably_undispatched_call_is_rolled_back_cleanly(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one case where "nothing was sent" may be asserted: the tool proves it.

    This is the counterpart to the test above, and the reason UNKNOWN is not
    simply hard-coded: when the provider can show the action never entered its
    send path, the reservation should be released rather than leaving a
    permanent cloud over the task.
    """
    task = rig.waiting_task()
    plan = rig.schedule(task)
    due = plan.due_at + timedelta(minutes=1)

    def send_that_dies_before_dispatch(**kwargs):
        # No attempt is recorded: the sandbox can prove this key never ran.
        raise ConnectionError("dns failure before the request was written")

    monkeypatch.setattr(rig.adapters, "send_reply", send_that_dies_before_dispatch)

    report = rig.sweeper.sweep(now=due)
    assert report.sent == 0
    assert rig.outbound() == []

    row = rig.store.get_work(plan.work_id)
    assert row["state"] == "CANCELLED"
    # The quota slot is returned, because nothing was consumed.
    assert rig.store.sends_in_window(rig.cfg.policy.account_id) == 0
