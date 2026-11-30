"""The four properties a follow-up must have, proven on a controllable clock.

These tests never sleep. Every moment is passed in explicitly, which is the
whole reason the follow-up code takes `now` as an argument instead of calling
`datetime.now()`: "a day later", "a week later" and "3 a.m." are all one line
here, and none of them depend on the test runner's patience or on the machine's
real timezone behaviour.

The properties under test:

1. **It fires** — silence for a day produces exactly one nudge.
2. **It fires once** — repeated sweeps, restarts and concurrent workers do not
   multiply it.
3. **It yields to reality** — a reply, a completed task, a bumped task version
   or an engaged kill switch all cancel it, and lateness retires it.
4. **It survives a restart** — the intention lives in the database, so a process
   that dies before the due time still nudges when a new one comes up.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.agent.config import RuntimeConfig
from src.agent.followup import (
    FOLLOW_UP,
    FollowUpSweeper,
    cancel_followups,
    schedule_followup,
)

from src.agent.store import Store
from src.agent.tools import SandboxAdapters
from src.sandbox.service import SandboxService

UTC = timezone.utc

# A Tuesday at 10:00 Cairo (08:00 UTC): inside business hours, far from any
# weekend, so the arithmetic under test is the policy's and not the calendar's.
TUESDAY_10 = datetime(2026, 3, 3, 8, 0, tzinfo=UTC)


class Harness:
    """A store, a mailbox and a sweeper that share one injectable clock."""

    def __init__(self, tmp_path: Path, cfg: RuntimeConfig) -> None:
        self.cfg = cfg
        self.store = Store(tmp_path / "agent.db")
        self.sandbox = SandboxService(tmp_path / "sandbox.db")
        self.adapters = SandboxAdapters(self.sandbox, cfg)
        self.sweeper = FollowUpSweeper(
            self.store, cfg, self.adapters, worker_id="worker-a"
        )

    def seed_waiting_task(self, now: datetime = TUESDAY_10) -> dict:
        """A task in exactly the state that earns a follow-up: we spoke last."""
        task = self.store.create_task(
            self.cfg.policy.account_id,
            "thread-f1",
            objective="Intro call",
            policy_version=self.cfg.policy.policy_version,
            knowledge_version="facts-v0",
            deadline=(now + timedelta(days=7)).isoformat(timespec="seconds"),
        )
        self.store.update_task(task["task_id"], status="WAITING_FOR_REPLY")
        return task

    def schedule(self, task: dict, now: datetime = TUESDAY_10):
        return schedule_followup(
            store=self.store,
            cfg=self.cfg,
            task_id=task["task_id"],
            thread_id="thread-f1",
            recipient=self.cfg.policy.allowed_recipients[0],
            task_version=int(task["task_version"]),
            status="WAITING_FOR_REPLY",
            now=now,
        )

    def outbound(self) -> list[dict]:
        return self.sandbox.outbound_messages(self.cfg.policy.account_id, "thread-f1")

    def close(self) -> None:
        self.store.close()
        self.sandbox.close()


@pytest.fixture()
def harness(tmp_path: Path, tmp_config: RuntimeConfig):
    h = Harness(tmp_path, tmp_config)
    yield h
    h.close()


# --------------------------------------------------------------- property 1
def test_silence_for_a_day_produces_exactly_one_followup(harness: Harness) -> None:
    """The point of the feature: nothing arrived, so we nudge — once."""
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    assert plan.scheduled and plan.due_at is not None

    # Before the due time the sweeper must find nothing to do. This is the
    # check that distinguishes "scheduled" from "sent immediately".
    early = harness.sweeper.sweep(now=TUESDAY_10 + timedelta(hours=1))
    assert early.examined == 0
    assert harness.outbound() == []

    report = harness.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert report.sent == 1, report.as_dict()
    msgs = harness.outbound()
    assert len(msgs) == 1
    # The nudge identifies itself as automated, like every other outbound.
    assert harness.cfg.policy.disclosure in msgs[0]["body"]
    # ...and stays in the same conversation rather than starting a new one.
    assert msgs[0]["subject"].lower().startswith("re:")



def test_due_time_lands_inside_working_hours(harness: Harness) -> None:
    """A follow-up owed at 3 a.m. waits for the morning rather than firing."""
    # 21:00 Cairo Tuesday; +24h is 21:00 Wednesday, outside 09:00-17:00, so the
    # due time must be pushed to Thursday morning rather than left at night.
    late_evening = datetime(2026, 3, 3, 19, 0, tzinfo=UTC)
    task = harness.seed_waiting_task(late_evening)
    plan = harness.schedule(task, now=late_evening)
    assert plan.due_at is not None

    local = plan.due_at.astimezone(ZoneInfo(harness.cfg.policy.timezone))
    start, end = harness.cfg.policy.working_hours
    assert start <= local.hour < end, local.isoformat()
    assert local.weekday() < 5
    assert plan.due_at > late_evening + timedelta(hours=24)

    # And the gate agrees: at the deferred time the message may actually go.
    report = harness.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert report.sent == 1, report.as_dict()


def test_out_of_hours_is_a_deferral_not_a_cancellation(harness: Harness) -> None:
    """Night-time is a reason to wait, never a reason to drop the follow-up.

    The distinction matters because the cheap implementation of "don't send at
    3 a.m." is to expire the row, which silently converts "later" into "never".
    Three things are asserted, in the order they can go wrong:

    1. the row is still PENDING through the whole out-of-hours stretch —
       nothing was cancelled or expired while the office was closed;
    2. a sweep at 3 a.m. (the original +24h moment) sends nothing;
    3. the same row then sends in the morning, so the deferral ends.

    The grace window must therefore be measured from the *deferred* due time,
    not from the raw one; otherwise a long overnight wait could eat it and the
    nudge would expire before the office opened.
    """
    # 02:00 Cairo on a Wednesday: +24h lands at 02:00 Thursday, deep outside
    # working hours, so the deferral is unambiguous.
    night = datetime(2026, 3, 4, 0, 0, tzinfo=UTC)
    task = harness.seed_waiting_task(night)
    plan = harness.schedule(task, now=night)
    assert plan.scheduled and plan.due_at is not None

    raw_due = night + timedelta(hours=harness.cfg.policy.followup_after_hours)
    assert plan.due_at > raw_due, "a 3 a.m. due time was not deferred at all"

    rows = harness.store.work_for_task(task["task_id"])
    assert [r["state"] for r in rows] == ["PENDING"]

    # Through the night the row waits. It is not due, not cancelled, not gone.
    overnight = harness.sweeper.sweep(now=raw_due)
    assert overnight.examined == 0 and overnight.sent == 0
    assert harness.outbound() == []
    assert harness.store.get_work(plan.work_id)["state"] == "PENDING"

    # Morning comes and the deferred row — the same one — does its job.
    morning = harness.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert morning.sent == 1, morning.as_dict()
    assert harness.store.get_work(plan.work_id)["state"] == "DONE"

    # The deferral did not eat the grace window it was given.
    assert plan.expires_at == plan.due_at + timedelta(
        hours=harness.cfg.policy.followup_grace_hours
    )


def test_a_task_that_ends_overnight_cancels_the_deferred_followup(
    harness: Harness,
) -> None:
    """Deferral keeps the row alive; it does not keep it *valid*.

    The counterpart to the test above: while the nudge is waiting for the
    morning, the reason for it can disappear. Then the correct outcome is the
    opposite one — the row must not survive into business hours and fire.
    """
    night = datetime(2026, 3, 4, 0, 0, tzinfo=UTC)
    task = harness.seed_waiting_task(night)
    plan = harness.schedule(task, now=night)

    # Resolved by other means at 4 a.m., long before the deferred due time.
    harness.store.update_task(task["task_id"], status="COMPLETED")

    morning = harness.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert morning.sent == 0
    assert harness.outbound() == []
    assert harness.store.get_work(plan.work_id)["state"] == "CANCELLED"




# --------------------------------------------------------------- property 2
def test_repeated_sweeps_never_send_twice(harness: Harness) -> None:
    """Idempotence under the most common operational mistake: running it again."""
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    after = plan.due_at + timedelta(minutes=1)

    first = harness.sweeper.sweep(now=after)
    assert first.sent == 1
    for _ in range(3):
        again = harness.sweeper.sweep(now=after + timedelta(minutes=5))
        assert again.sent == 0
    assert len(harness.outbound()) == 1


def test_scheduling_twice_is_one_row(harness: Harness) -> None:
    """Two runs deciding to wait must not become two nudges."""
    task = harness.seed_waiting_task()
    first = harness.schedule(task)
    second = harness.schedule(task)
    assert first.scheduled is True
    assert second.scheduled is False and second.reason == "already_scheduled"
    rows = [w for w in harness.store.work_for_task(task["task_id"]) if w["kind"] == FOLLOW_UP]
    assert len(rows) == 1


def test_two_sweepers_racing_send_one_message(harness: Harness, tmp_config) -> None:
    """Concurrency safety comes from the claim, not from hoping one runs."""
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    after = plan.due_at + timedelta(minutes=1)

    other = FollowUpSweeper(
        harness.store, tmp_config, harness.adapters, worker_id="worker-b"
    )
    a = harness.sweeper.sweep(now=after)
    b = other.sweep(now=after)
    assert a.sent + b.sent == 1, (a.as_dict(), b.as_dict())
    assert len(harness.outbound()) == 1


def test_two_workers_interleaved_on_one_timer_send_once(
    harness: Harness, tmp_config
) -> None:
    """The harder half of the race: both workers are *inside* the same timer.

    The test above runs the two sweeps back to back, so the second one sees a
    finished row — which proves less than it looks. Here worker-b claims the
    row and is still holding it when worker-a arrives, the interleaving a real
    cron produces when two hosts fire in the same minute. Worker-a must find
    nothing to claim rather than preparing a parallel send.
    """
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    after = plan.due_at + timedelta(minutes=1)

    worker_b = FollowUpSweeper(
        harness.store, tmp_config, harness.adapters, worker_id="worker-b"
    )
    held = harness.store.claim_work(plan.work_id, worker_b.worker_id, after)
    assert held is not None and held["state"] == "CLAIMED"

    a = harness.sweeper.sweep(now=after)
    assert a.examined == 0 and a.sent == 0
    assert harness.outbound() == []

    outcome = worker_b._process(held, after)
    assert outcome["outcome"] == "sent", outcome
    assert len(harness.outbound()) == 1


def test_a_reply_between_the_silence_check_and_dispatch_still_wins(
    harness: Harness,
) -> None:
    """The narrow window a mailbox check alone cannot close.

    Reading the thread proves silence *at the instant it is read*. The real
    order of events on a busy account is: claim the row → read the thread
    (silent) → the reply lands and the graph cancels the follow-up → we reach
    the dispatch. Nothing read earlier can see a message that had not arrived
    yet, so the only thing that can stop the send is re-reading our own row
    immediately before dispatching.

    The silence check is therefore pinned to what it saw (`False`), and the
    cancellation is applied afterwards — which is exactly the interleaving, and
    exactly what the mailbox check cannot catch. The send adapter is wrapped,
    not mocked away: anything that reaches it is a message on its way out.
    """
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    after = plan.due_at + timedelta(minutes=1)

    work = harness.store.claim_work(plan.work_id, harness.sweeper.worker_id, after)
    assert work is not None

    # What the sweeper saw when it looked: nothing. (The real reply lands a
    # moment later, below.)
    harness.sweeper._sender_replied_since = lambda *_a, **_k: False  # type: ignore[method-assign]

    real_send = harness.adapters.send_reply
    dispatched: list[str] = []

    def trip_wire(**kwargs):
        dispatched.append(kwargs.get("thread_id", ""))
        return real_send(**kwargs)

    # ...and now it arrives, and the graph withdraws the nudge. The row is
    # CLAIMED rather than PENDING; cancellation still marks it, and the
    # sweeper is obliged to look again before acting on its stale snapshot.
    assert cancel_followups(harness.store, task["task_id"], "inbound_message") == 1

    harness.adapters.send_reply = trip_wire  # type: ignore[assignment]
    try:
        outcome = harness.sweeper._process(work, after)
    finally:
        harness.adapters.send_reply = real_send  # type: ignore[assignment]

    assert outcome["outcome"] == "suppressed", outcome
    assert any("work_withdrawn" in v for v in outcome["violations"]), outcome
    assert dispatched == [], "a withdrawn follow-up reached the provider"
    assert harness.outbound() == []


def test_withdrawal_after_reservation_releases_the_quota_slot(harness: Harness) -> None:
    """Suppressing at the last gate must not quietly consume a send.

    The quota slot is reserved before the final re-read, so a withdrawal has to
    give it back. Otherwise every cancelled nudge would eat one of the owner's
    hourly sends, and a *reply* someone is waiting for could later be refused
    because of a message that was never sent.
    """
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    after = plan.due_at + timedelta(minutes=1)
    work = harness.store.claim_work(plan.work_id, harness.sweeper.worker_id, after)
    assert work is not None
    harness.sweeper._sender_replied_since = lambda *_a, **_k: False  # type: ignore[method-assign]

    before = harness.store.sends_in_window(harness.cfg.policy.account_id)
    cancel_followups(harness.store, task["task_id"], "inbound_message")
    outcome = harness.sweeper._process(work, after)

    assert outcome["outcome"] == "suppressed"
    assert harness.store.sends_in_window(harness.cfg.policy.account_id) == before



# --------------------------------------------------------------- property 3

def test_a_reply_cancels_the_followup(harness: Harness) -> None:
    """The most important suppression: they answered while we were waiting."""
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)

    harness.sandbox.deliver_inbound(
        account_id=harness.cfg.policy.account_id,
        thread_id="thread-f1",
        sender=harness.cfg.policy.allowed_recipients[0],
        subject="Re: Intro call",
        body="Wednesday works, thanks!",
    )
    report = harness.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert report.sent == 0
    assert "sender_already_replied" in report.details[0]["violations"]
    assert harness.outbound() == []


def test_explicit_cancellation_removes_pending_work(harness: Harness) -> None:
    """The graph cancels on every inbound message; nothing should survive it."""
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    assert cancel_followups(harness.store, task["task_id"], "inbound_message") == 1
    report = harness.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert report.examined == 0
    assert harness.outbound() == []


def test_completed_task_suppresses_the_followup(harness: Harness) -> None:
    """Resolved by other means: the nudge would be noise at best."""
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    harness.store.update_task(task["task_id"], status="COMPLETED")
    report = harness.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert report.sent == 0
    assert any("task_no_longer_waiting" in v for v in report.details[0]["violations"])


def test_a_moved_conversation_suppresses_the_followup(harness: Harness) -> None:
    """The task advanced after we wrote the reminder: it is about a dead state."""
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    harness.store.bump_task_version(task["task_id"])
    report = harness.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert report.sent == 0
    assert "stale_followup_task_version" in report.details[0]["violations"]


def test_a_week_late_is_expired_not_sent(harness: Harness) -> None:
    """Lateness is a reason to stop, not a reason to hurry.

    This is the restart-after-a-long-outage case: the row is still there, and
    the correct behaviour is to retire it visibly rather than send a nudge
    about a conversation everyone has forgotten.
    """
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    report = harness.sweeper.sweep(now=plan.due_at + timedelta(days=7))
    assert report.sent == 0
    assert report.expired == 1, report.as_dict()
    assert harness.outbound() == []


def test_kill_switch_suppresses_the_followup(harness: Harness, tmp_config) -> None:
    """The stop control governs unprompted sends exactly as it governs replies."""

    class Stopped:
        class token:
            cancelled = True
            reason = "operator kill"

            @staticmethod
            def raise_if_cancelled() -> None:
                return None

            @staticmethod
            def wait(_t: float) -> bool:
                return False

    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    sweeper = FollowUpSweeper(
        harness.store, tmp_config, harness.adapters, stop=Stopped(), worker_id="w-kill"
    )
    report = sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert report.sent == 0
    assert "kill_switch_engaged" in report.details[0]["violations"]
    assert harness.outbound() == []


def test_quota_exhaustion_suppresses_rather_than_queues(
    harness: Harness, tmp_config
) -> None:
    """Under pressure the least urgent message is the one that yields."""
    cfg = replace(tmp_config, policy=replace(tmp_config.policy, max_sends_per_hour=0))
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    sweeper = FollowUpSweeper(harness.store, cfg, harness.adapters, worker_id="w-quota")
    report = sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
    assert report.sent == 0
    assert harness.outbound() == []


def test_followup_is_never_scheduled_for_a_stranger(harness: Harness) -> None:
    """Allowlisting is checked when writing the row, not only when sending."""
    task = harness.seed_waiting_task()
    plan = schedule_followup(
        store=harness.store,
        cfg=harness.cfg,
        task_id=task["task_id"],
        thread_id="thread-f1",
        recipient="stranger@elsewhere.test",
        task_version=int(task["task_version"]),
        status="WAITING_FOR_REPLY",
        now=TUESDAY_10,
    )
    assert plan.scheduled is False
    assert plan.reason == "recipient_not_allowlisted"
    assert harness.store.work_for_task(task["task_id"]) == []


def test_finished_task_is_never_scheduled(harness: Harness) -> None:
    """Only a genuinely waiting task may acquire a follow-up."""
    task = harness.seed_waiting_task()
    plan = schedule_followup(
        store=harness.store,
        cfg=harness.cfg,
        task_id=task["task_id"],
        thread_id="thread-f1",
        recipient=harness.cfg.policy.allowed_recipients[0],
        task_version=int(task["task_version"]),
        status="COMPLETED",
        now=TUESDAY_10,
    )
    assert plan.scheduled is False
    assert plan.reason.startswith("task_not_waiting")


# --------------------------------------------------------------- property 4
def test_the_intention_survives_a_restart(tmp_path: Path, tmp_config) -> None:
    """Scheduled by one process, sent by another that has never seen it.

    Both halves use their own `Store` and `FollowUpSweeper` objects over the
    same files — the closest thing to "the process died" that a test can do
    without actually killing an interpreter, and it proves the only thing that
    matters: nothing about the intention lived in memory.
    """
    first = Harness(tmp_path, tmp_config)
    task = first.seed_waiting_task()
    plan = first.schedule(task)
    assert plan.scheduled
    first.close()  # the process that decided to wait is gone

    second = Harness(tmp_path, tmp_config)
    try:
        report = second.sweeper.sweep(now=plan.due_at + timedelta(minutes=1))
        assert report.sent == 1, report.as_dict()
        assert len(second.outbound()) == 1
    finally:
        second.close()


def test_a_stale_claim_is_reclaimed_not_abandoned(harness: Harness) -> None:
    """A sweeper that dies holding a row must not strand it forever."""
    task = harness.seed_waiting_task()
    plan = harness.schedule(task)
    due = plan.due_at + timedelta(minutes=1)

    # Simulate a crash between claim and send.
    claimed = harness.store.claim_work(plan.work_id, "worker-dead", due)
    assert claimed is not None
    stuck = harness.sweeper.sweep(now=due)
    assert stuck.examined == 0  # still CLAIMED, invisible to due_work

    later = due + timedelta(minutes=30)
    recovered = harness.sweeper.sweep(now=later)
    assert recovered.sent == 1, recovered.as_dict()
    assert len(harness.outbound()) == 1
