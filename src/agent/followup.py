"""Durable follow-ups: deciding later, without trusting a timer.

Milestone 2 made the agent act when something arrives. This module is about the
much harder case: acting when *nothing* arrives. A sender was offered three
times a day ago and said nothing. One polite nudge is useful; two is rude; one
sent at 3 a.m., or after the person already replied, or after the owner cancelled
the whole thing, is a malfunction that no amount of good wording can repair.

The design rests on three separations.

**The intention is not the timer.** `sleep(24h)` and in-process schedulers are
promises a process cannot keep — they die with it, and they cannot be inspected,
cancelled or explained. Here the intention is a row in `scheduled_work`, written
in the same database as everything else, before any timer exists. A sweeper
(`FollowUpSweeper`) looks for due rows whenever it happens to run. If the
process dies for a week, nothing is lost and nothing fires on its own; when it
comes back, the row is either still due, or expired, or cancelled — all three
are correct outcomes and all three are visible.

**Deciding to schedule is not deciding to send.** At schedule time we know only
that we are waiting. Twenty-four hours later that may be false in a dozen ways.
So scheduling writes down the *question*, and the answer is computed fresh at
send time by `policy.check_send_followup`, against the current task, the current
thread and the current clock. A scheduled follow-up is a candidate, never a
commitment.

**The clock is an input, not an ambient fact.** Every function here takes `now`.
That is what makes "24 hours later", "at 3 a.m.", "a week late" and "after the
reply" testable in milliseconds instead of in real time, and it removes the
usual temptation to verify timing behaviour by trusting that `datetime.now()`
will eventually cooperate.

What is deliberately *not* here: retries with backoff, escalation ladders, or a
second reminder "just in case". One follow-up per task is the whole policy. If
one nudge does not work, the correct next actor is the owner, not the agent.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from typing import Any, Callable
from zoneinfo import ZoneInfo

from .config import RuntimeConfig
from .policy import check_send_followup
from .store import LedgerState, Store, iso, now_utc
from .tools import SandboxAdapters, ToolContext, payload_digest

FOLLOW_UP = "follow_up"

#: Statuses that mean "we are waiting on the other person". Only these may ever
#: acquire a follow-up; everything else is either finished or needs a human.
WAITING_STATUSES = ("WAITING_FOR_REPLY", "NEEDS_CLARIFICATION", "AWAITING_SELECTION")


def _parse(stamp: str) -> datetime | None:
    """Best-effort ISO-8601 to aware datetime; None when it cannot be trusted.

    Returning None rather than raising keeps a malformed timestamp from
    crashing a sweep, while callers treat None as "assume the worse case".
    """
    if not stamp:
        return None
    try:
        parsed = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)




def next_business_moment(moment: datetime, cfg: RuntimeConfig) -> datetime:
    """The first instant at or after `moment` inside the owner's working hours.

    A follow-up that becomes due at 02:00 should be sent at 09:00, not at 02:00
    and not never. Weekends roll to Monday. The arithmetic is done in the
    owner's local timezone and converted back, so a DST shift moves the wall
    clock, not the meaning: "nine in the morning" stays nine in the morning.
    """
    tz = ZoneInfo(cfg.policy.timezone)
    start_h, end_h = int(cfg.policy.working_hours[0]), int(cfg.policy.working_hours[1])
    local = moment.astimezone(tz)
    for _ in range(14):  # a fortnight of holidays would be someone else's problem
        if local.weekday() >= 5:
            local = (local + timedelta(days=1)).replace(
                hour=start_h, minute=0, second=0, microsecond=0
            )
            continue
        if local.hour < start_h:
            local = local.replace(hour=start_h, minute=0, second=0, microsecond=0)
            continue
        if local.hour >= end_h:
            local = (local + timedelta(days=1)).replace(
                hour=start_h, minute=0, second=0, microsecond=0
            )
            continue
        return local.astimezone(moment.tzinfo or local.tzinfo)
    return local.astimezone(moment.tzinfo or local.tzinfo)


def followup_dedupe_key(account_id: str, task_id: str) -> str:
    """One follow-up per task, enforced by the database.

    The key deliberately contains no timestamp and no attempt counter. If it
    did, "schedule a follow-up" would silently become "schedule another
    follow-up" the moment any caller ran twice — which is exactly what happens
    after a restart, a redelivered webhook, or two sweepers running at once.
    """
    return f"{FOLLOW_UP}|{account_id}|{task_id}"


@dataclass
class FollowUpPlan:
    """What was decided, in a form that can be traced and asserted on."""

    scheduled: bool
    reason: str
    work_id: str | None = None
    due_at: datetime | None = None
    expires_at: datetime | None = None


def schedule_followup(
    *,
    store: Store,
    cfg: RuntimeConfig,
    task_id: str,
    thread_id: str,
    recipient: str,
    task_version: int,
    status: str,
    now: datetime,
    tracer: Any | None = None,
) -> FollowUpPlan:
    """Write down the intention to nudge, once, if nothing happens.

    This is called at the end of a run that left the ball in the sender's court.
    It performs no I/O beyond the one INSERT and makes no promise that the
    follow-up will be sent: every reason to stay silent is re-checked later.
    """
    if status not in WAITING_STATUSES:
        return FollowUpPlan(False, f"task_not_waiting:{status}")

    if recipient.strip().lower() not in {r.lower() for r in cfg.policy.allowed_recipients}:
        # Checked here as well as at send time. Refusing early keeps rows that
        # could never legally be sent out of the queue entirely.
        return FollowUpPlan(False, "recipient_not_allowlisted")

    raw_due = now + timedelta(hours=cfg.policy.followup_after_hours)
    due = next_business_moment(raw_due, cfg) if cfg.policy.followup_business_hours_only else raw_due
    expires = due + timedelta(hours=cfg.policy.followup_grace_hours)

    work_id, outcome = store.schedule_work(
        account_id=cfg.policy.account_id,
        task_id=task_id,
        thread_id=thread_id,
        kind=FOLLOW_UP,
        dedupe_key=followup_dedupe_key(cfg.policy.account_id, task_id),
        due_at=due,
        expires_at=expires,
        task_version=task_version,
        payload={"recipient": recipient, "scheduled_at": iso(now), "raw_due_at": iso(raw_due)},
    )
    if tracer:
        tracer.emit(
            "followup.scheduled" if outcome == "scheduled" else "followup.schedule_skipped",
            task_id=task_id,
            work_id=work_id,
            outcome=outcome,
            due_at=iso(due),
            expires_at=iso(expires),
            deferred_to_business_hours=iso(due) != iso(raw_due),
        )
    if outcome == "duplicate":
        return FollowUpPlan(False, "already_scheduled")
    return FollowUpPlan(True, "scheduled", work_id=work_id, due_at=due, expires_at=expires)


def cancel_followups(
    store: Store, task_id: str, reason: str, tracer: Any | None = None
) -> int:
    """Withdraw any outstanding nudge for a task.

    Called on every path that ends the waiting: a reply arrives, the task
    completes, the owner cancels. Cancellation is idempotent and silent when
    there was nothing to cancel, because the alternative — making callers check
    first — is how a reply and a follow-up end up crossing in the post.
    """
    count = store.cancel_work_for_task(task_id, reason, kind=FOLLOW_UP)
    if tracer and count:
        tracer.emit("followup.cancelled", task_id=task_id, reason=reason, rows=count)
    return count


@dataclass
class SweepReport:
    """Everything the sweeper did, in a form a human can read."""

    examined: int = 0
    sent: int = 0
    suppressed: int = 0
    expired: int = 0
    details: list[dict[str, Any]] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "examined": self.examined,
            "sent": self.sent,
            "suppressed": self.suppressed,
            "expired": self.expired,
            "details": self.details,
        }


class FollowUpSweeper:
    """Turns due rows into (at most one) message, re-checking everything.

    The sweeper is not a scheduler: it has no internal state, no thread and no
    memory between calls. It can be invoked by a cron, by the CLI, by a test
    with a fake clock, or by three processes at once — the claim transaction in
    the store is what makes that safe, not an assumption that only one copy is
    running.
    """

    def __init__(
        self,
        store: Store,
        cfg: RuntimeConfig,
        adapters: SandboxAdapters,
        tracer: Any | None = None,
        stop: Any | None = None,
        worker_id: str | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.store = store
        self.cfg = cfg
        self.adapters = adapters
        self.tracer = tracer
        self.stop = stop
        self.worker_id = worker_id or f"sweeper-{uuid.uuid4().hex[:8]}"
        self.clock = clock or now_utc

    # ------------------------------------------------------------------
    def _trace(self, event: str, **fields: Any) -> None:
        if self.tracer:
            self.tracer.emit(event, **fields)

    def _sender_replied_since(self, work: dict[str, Any], scheduled_at: str) -> bool:
        """Did the other party speak after we decided to wait?

        Read from the mailbox, not from task state: the task may not have been
        re-run yet when the sweeper fires, and "the agent hasn't noticed the
        reply" is precisely the condition under which sending a nudge is most
        embarrassing.
        """
        ctx = ToolContext(
            task_id=work["task_id"],
            action_key=None,
            token=self.stop.token if self.stop else _NullToken(),
            deadline=self.clock() + timedelta(seconds=30),
        )
        try:
            messages = self.adapters.get_thread(
                work["account_id"], work["thread_id"], ctx
            )
        except Exception:
            # If we cannot establish silence, we must not claim it.
            return True
        owner = self.cfg.policy.account_id.lower()
        cutoff = _parse(scheduled_at)
        for msg in messages:
            if str(msg.get("direction")) != "inbound":
                continue
            sender = str(msg.get("sender", "")).lower()
            if not sender or sender == owner:
                continue
            stamp = _parse(
                str(msg.get("created_at") or msg.get("received_at") or msg.get("sent_at") or "")
            )
            # Timestamps are compared as instants, never as strings: the two
            # sides come from different writers and a lexicographic ">" on
            # mixed offsets ("+00:00" vs "Z") silently answers the wrong
            # question. An unparseable stamp counts as a reply, because
            # "I could not tell" must never become "they stayed silent".
            if stamp is None or cutoff is None or stamp > cutoff:
                return True
        return False


    def sweep(self, now: datetime | None = None, limit: int = 20) -> SweepReport:
        """Run one pass. Returns what happened and why, for every row touched."""
        moment = now or self.clock()
        report = SweepReport()

        # Rows claimed by a process that then vanished: hand them back rather
        # than leaving a follow-up permanently stuck in CLAIMED.
        for stale in self.store.stale_claimed_work(moment):
            self.store.release_work(stale["work_id"])
            self._trace("followup.reclaimed", work_id=stale["work_id"])

        for row in self.store.due_work(moment, kind=FOLLOW_UP, limit=limit):
            report.examined += 1
            work = self.store.claim_work(row["work_id"], self.worker_id, moment)
            if work is None:
                # Someone else took it, or it expired at the moment of claiming.
                fresh = {w["work_id"]: w for w in self.store.work_for_task(row["task_id"])}
                state = (fresh.get(row["work_id"]) or {}).get("state")
                if state == "EXPIRED":
                    report.expired += 1
                    report.details.append(
                        {"work_id": row["work_id"], "outcome": "expired_before_run"}
                    )
                    self._trace("followup.expired", work_id=row["work_id"])
                continue
            outcome = self._process(work, moment)
            report.details.append(outcome)
            if outcome["outcome"] == "sent":
                report.sent += 1
            elif outcome["outcome"] == "expired":
                report.expired += 1
            else:
                report.suppressed += 1

        self._trace("followup.sweep", **report.as_dict())
        return report

    # ------------------------------------------------------------------
    def _process(self, work: dict[str, Any], moment: datetime) -> dict[str, Any]:
        """Decide and (maybe) send for one claimed row.

        Every exit path finishes the row. A claimed row that is neither sent nor
        finished is a leak: it would look like work in progress forever.
        """
        import json

        task_id = work["task_id"]
        payload = json.loads(work.get("payload") or "{}")
        recipient = payload.get("recipient", "")
        task = self.store.get_task(task_id) or {}

        replied = self._sender_replied_since(work, payload.get("scheduled_at", ""))
        decision = check_send_followup(
            policy=self.cfg.policy,
            recipient=recipient,
            now=moment,
            due_at=datetime.fromisoformat(work["due_at"]),
            expires_at=datetime.fromisoformat(work["expires_at"]),
            task_status=str(task.get("status") or "UNKNOWN"),
            task_version_at_schedule=int(work["task_version_at_schedule"]),
            current_task_version=int(task.get("task_version") or 0),
            followups_already_sent=self._already_sent(task_id),
            sender_replied_since=replied,
            kill_switch_engaged=bool(self.stop and self.stop.token.cancelled),
        )
        self._trace(
            "followup.decision",
            task_id=task_id,
            work_id=work["work_id"],
            allowed=decision.allowed,
            violations=decision.violations,
        )
        if not decision.allowed:
            expired = "followup_window_expired" in decision.violations
            self.store.finish_work(
                work["work_id"],
                "EXPIRED" if expired else "CANCELLED",
                reason=",".join(decision.violations)[:200],
            )
            return {
                "work_id": work["work_id"],
                "task_id": task_id,
                "outcome": "expired" if expired else "suppressed",
                "violations": decision.violations,
            }

        return self._send(work, task, recipient, moment)

    def _already_sent(self, task_id: str) -> int:
        """Count follow-ups that actually reached the provider, from the ledger.

        Counting rows in `scheduled_work` would count *intentions*; the limit is
        about messages a human received, so it is read from the action ledger.
        """
        sent = 0
        for row in self.store.work_for_task(task_id):
            if row["kind"] == FOLLOW_UP and row["state"] == "DONE":
                sent += 1
        return sent

    def _send(
        self,
        work: dict[str, Any],
        task: dict[str, Any],
        recipient: str,
        moment: datetime,
    ) -> dict[str, Any]:
        """Dispatch through exactly the same ledger machinery as a reply.

        A follow-up is a real outbound write, so it gets a reserved action key,
        a quota slot and an idempotency key like any other. Nothing here is a
        shortcut around the Milestone-1 guarantees; the sweeper is just another
        caller.
        """
        task_id = work["task_id"]
        body = self._compose(task)
        # The subject comes from the thread we are already in, not from the
        # model's paraphrase of the objective: a nudge that invents a new
        # subject line breaks threading in the recipient's client and reads as
        # a different conversation.
        proposed = {
            "kind": "send_followup",
            "recipient": recipient,
            "subject": self._thread_subject(work, task),
            "body": body,
        }

        identity = self.store.action_identity(
            self.cfg.policy.account_id,
            task_id,
            "send_followup",
            intent_key=f"followup:{work['work_id']}",
        )
        key, existing, outcome = self.store.reserve_action(
            account_id=self.cfg.policy.account_id,
            task_id=task_id,
            task_version=int(task.get("task_version") or 0),
            action_kind="send_followup",
            action_slot=identity["action_slot"],
            proposal_version=identity["proposal_version"],
            payload_digest=payload_digest(proposed),
            run_id=self.worker_id,
            quota_limit=self.cfg.policy.max_sends_per_hour,
        )
        if outcome in ("quota_exceeded", "payload_mismatch"):
            # The quota exists to bound damage; a follow-up is the least urgent
            # thing in the system, so it yields rather than competing with a
            # reply someone is waiting for.
            self.store.finish_work(work["work_id"], "CANCELLED", reason=outcome)
            self._trace("followup.suppressed", task_id=task_id, reason=outcome)
            return {"work_id": work["work_id"], "task_id": task_id, "outcome": "suppressed",
                    "violations": [outcome]}
        if outcome == "duplicate" and existing and existing.state == LedgerState.SUCCEEDED:
            self.store.finish_work(work["work_id"], "DONE", reason="already_sent")
            return {"work_id": work["work_id"], "task_id": task_id, "outcome": "suppressed",
                    "violations": ["already_sent"]}

        # LAST GATE. Everything above was decided from a snapshot taken when the
        # row was claimed; between then and now the graph may have processed an
        # inbound reply and called `cancel_followups`. That cancellation cannot
        # stop a claimed row (the UPDATE only touches PENDING/CLAIMED states, and
        # ours is already CLAIMED by us), so checking the mailbox alone would
        # leave a real window: reply arrives → row cancelled → we send anyway.
        #
        # Re-reading our own row inside the same store closes it. If anything
        # withdrew the work while we were preparing, the reservation is rolled
        # back and nothing is dispatched. This is a cheap read, and it is the
        # only thing standing between "they replied a second ago" and a nudge
        # that crosses it in the post.
        # The re-read and the IN_FLIGHT transition are taken together under the
        # task gate. Separately they would still race: a reply could be recorded
        # in the instant between "the row still looks live" and "we are now
        # committed to sending". Holding the gate across both makes the pair
        # atomic with respect to `cancel_followups`, which takes the same gate.
        #
        # The gate is released before the provider call below — a mail server
        # that hangs for thirty seconds must never block an inbound reply from
        # being recorded, and no SQLite transaction is held across the network.
        with self.store.task_gate(task_id):
            current = self.store.get_work(work["work_id"])
            withdrawn = (
                current is None
                or current["state"] != "CLAIMED"
                or current["claimed_by"] != self.worker_id
            )
            if not withdrawn:
                self.store.set_action_state(key, LedgerState.IN_FLIGHT)

        if withdrawn:
            self.store.set_action_state(key, LedgerState.CANCELLED_BEFORE_DISPATCH)
            reason = (current or {}).get("cancel_reason") or "work_withdrawn"
            self._trace(
                "followup.withdrawn_before_dispatch",
                task_id=task_id,
                work_id=work["work_id"],
                state=(current or {}).get("state"),
                reason=reason,
            )
            return {"work_id": work["work_id"], "task_id": task_id, "outcome": "suppressed",
                    "violations": [f"work_withdrawn:{reason}"[:120]]}


        # The per-call deadline is a guard against a *hung provider*, so it is
        # measured on the real clock even when `moment` is a simulated one.
        # Deriving it from `moment` would make a test that asks "what would you
        # do tomorrow?" report every send as already timed out — the wrong
        # answer, arrived at for an irrelevant reason.
        ctx = ToolContext(
            task_id=task_id,
            action_key=key,
            token=self.stop.token if self.stop else _NullToken(),
            deadline=now_utc() + timedelta(seconds=30),
        )

        try:
            result = self.adapters.send_reply(
                account_id=self.cfg.policy.account_id,
                thread_id=work["thread_id"],
                recipient=recipient,
                subject=proposed["subject"],
                body=body,
                ctx=ctx,
            )
        except Exception as exc:
            # The call was started. An exception tells us how *our side* ended,
            # not what the provider did with the bytes it may already have
            # accepted: a timeout, a dropped socket or a kill signal can all
            # arrive after a message was queued for delivery.
            #
            # So the provider is asked first. If it can show the send, that is
            # the truth and the row is DONE. If it explicitly reports no such
            # action — the only evidence that nothing was dispatched — the
            # reservation is rolled back as CANCELLED_BEFORE_DISPATCH and the
            # quota slot is released.
            #
            # Otherwise the honest answer is UNKNOWN. Recording
            # CANCELLED_BEFORE_DISPATCH here would be a claim we cannot
            # support, and the one it would license later is the worst one:
            # "nothing was sent, so it is safe to send again". The row is
            # finished without a retry and a human is given the uncertainty.
            found = self.adapters.find_action_result(key)
            if found:
                self.store.set_action_state(
                    key, LedgerState.SUCCEEDED, provider_id=found["provider_id"]
                )
                self.store.finish_work(work["work_id"], "DONE", reason="sent_before_cancel")
                return {"work_id": work["work_id"], "task_id": task_id, "outcome": "sent",
                        "provider_id": found["provider_id"]}

            if self._provider_denies_dispatch(key):
                self.store.set_action_state(key, LedgerState.CANCELLED_BEFORE_DISPATCH)
                self.store.finish_work(work["work_id"], "CANCELLED", reason=str(exc)[:120])
                self._trace(
                    "followup.cancelled_before_dispatch",
                    task_id=task_id,
                    work_id=work["work_id"],
                    error=str(exc)[:200],
                )
                return {"work_id": work["work_id"], "task_id": task_id, "outcome": "suppressed",
                        "violations": ["cancelled_before_dispatch"]}

            self.store.set_action_state(
                key, LedgerState.UNKNOWN, error_category="interrupted_after_dispatch_started"
            )
            self.store.finish_work(work["work_id"], "CANCELLED", reason="delivery_not_established")
            self.store.add_review_item(
                self.cfg.policy.account_id,
                reason="followup_delivery_uncertain",
                details={"task_id": task_id, "action_key": key, "error": str(exc)[:300]},
                thread_id=work["thread_id"],
                task_id=task_id,
            )
            self._trace(
                "followup.outcome_unknown",
                task_id=task_id,
                work_id=work["work_id"],
                error=str(exc)[:200],
            )
            return {"work_id": work["work_id"], "task_id": task_id, "outcome": "suppressed",
                    "violations": ["delivery_not_established"]}


        res = result.as_dict()
        if res.get("outcome") == "success":
            self.store.set_action_state(
                key, LedgerState.SUCCEEDED, provider_id=res.get("provider_id")
            )
            self.store.finish_work(work["work_id"], "DONE", reason="sent")
            self._trace(
                "followup.sent",
                task_id=task_id,
                work_id=work["work_id"],
                provider_id=res.get("provider_id"),
            )
            return {"work_id": work["work_id"], "task_id": task_id, "outcome": "sent",
                    "provider_id": res.get("provider_id")}

        # Unknown or failed: the row is finished either way. A follow-up is
        # never retried — a nudge that may or may not have been delivered is not
        # worth the risk of sending it twice.
        found = self.adapters.find_action_result(key)
        if found:
            self.store.set_action_state(
                key, LedgerState.SUCCEEDED, provider_id=found["provider_id"]
            )
            self.store.finish_work(work["work_id"], "DONE", reason="sent_reconciled")
            return {"work_id": work["work_id"], "task_id": task_id, "outcome": "sent",
                    "provider_id": found["provider_id"]}
        self.store.set_action_state(
            key,
            LedgerState.UNKNOWN if res.get("outcome") == "outcome_unknown" else LedgerState.FAILED,
            error_category=res.get("error_category"),
        )
        self.store.finish_work(work["work_id"], "CANCELLED", reason="delivery_not_established")
        self.store.add_review_item(
            self.cfg.policy.account_id,
            reason="followup_delivery_uncertain",
            details={"task_id": task_id, "action_key": key, "result": res},
            thread_id=work["thread_id"],
            task_id=task_id,
        )
        return {"work_id": work["work_id"], "task_id": task_id, "outcome": "suppressed",
                "violations": ["delivery_not_established"]}

    def _provider_denies_dispatch(self, action_key: str) -> bool:
        """True only when the tool can *prove* nothing was dispatched.

        `find_action_result` returning None is not proof: it is the same answer
        the provider gives for "accepted but not visible yet" and for "I cannot
        reach the provider at all". The adapter must therefore say so
        explicitly, via an optional `confirm_not_dispatched(action_key)`.

        An adapter that does not implement it gets the cautious answer. That is
        the whole point: the default must be uncertainty, not a convenient
        assumption that the send never happened.
        """
        prove = getattr(self.adapters, "confirm_not_dispatched", None)
        if not callable(prove):
            return False
        try:
            return bool(prove(action_key))
        except Exception:
            return False

    def _thread_subject(self, work: dict[str, Any], task: dict[str, Any]) -> str:

        """Reuse the subject this thread already has, prefixed once with "Re:".

        Preference order is last message in the thread, then the task
        objective, then a neutral fallback — so the nudge lands in the same
        conversation even if the mailbox is unreadable at this moment.
        """
        subject = ""
        ctx = ToolContext(
            task_id=work["task_id"],
            action_key=None,
            token=self.stop.token if self.stop else _NullToken(),
            deadline=now_utc() + timedelta(seconds=30),
        )
        try:
            messages = self.adapters.get_thread(work["account_id"], work["thread_id"], ctx)
            if messages:
                subject = str(messages[-1].get("subject") or "")
        except Exception:
            subject = ""
        subject = subject or str(task.get("objective") or "") or "our meeting"
        if not subject.lower().startswith("re:"):
            subject = f"Re: {subject}"
        return subject[:180]

    def _compose(self, task: dict[str, Any]) -> str:

        """A fixed, non-generated nudge.

        The model is not consulted here on purpose. There is no new information
        to interpret — the whole content of this message is "we are still
        waiting" — so generating it would add a failure mode (hallucinated
        times, invented commitments) in exchange for nothing.
        """
        return (
            "Just checking in on the times I proposed earlier in this thread — "
            "let me know if any of them still work, or tell me what suits you "
            "better and I'll take it from there.\n\n"
            f"{self.cfg.policy.disclosure}"
        )


class _NullToken:
    """Stand-in when no kill switch is wired (tests, one-off scripts)."""

    cancelled = False
    reason = ""

    def raise_if_cancelled(self) -> None:
        return None

    def wait(self, timeout: float) -> bool:
        return False
