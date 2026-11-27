"""Startup recovery.

Two kinds of leftovers can exist after a crash or a kill:

1. Triggers that were *received* but whose run never completed
   (`processed_events.phase == 'RECEIVED'`).
2. Ledger rows left in PREPARED / IN_FLIGHT / UNKNOWN.

Neither is ever "fixed" by blindly re-sending. The sweep only:
  - asks the provider whether the action key already produced an effect,
  - closes the row as SUCCEEDED when the provider confirms it,
  - releases a reservation that provably never left the process (PREPARED),
  - and escalates everything else to a human review item.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .store import LedgerState, Store
from .tools import SandboxAdapters


@dataclass
class RecoveryReport:
    events_abandoned: list[str] = field(default_factory=list)
    actions_confirmed: list[str] = field(default_factory=list)
    actions_released: list[str] = field(default_factory=list)
    actions_escalated: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "events_abandoned": self.events_abandoned,
            "actions_confirmed": self.actions_confirmed,
            "actions_released": self.actions_released,
            "actions_escalated": self.actions_escalated,
        }

    @property
    def is_empty(self) -> bool:
        return not (
            self.events_abandoned
            or self.actions_confirmed
            or self.actions_released
            or self.actions_escalated
        )


def recover(
    store: Store,
    adapters: SandboxAdapters,
    account_id: str,
    tracer: Any | None = None,
) -> RecoveryReport:
    report = RecoveryReport()

    def emit(name: str, **fields: Any) -> None:
        if tracer is not None:
            tracer.emit(name, **fields)

    # --- 1. actions first: they are the ones with external consequences ---
    #
    # The provider lookup is deliberately performed *outside* any SQLite
    # transaction: it is a potentially slow external call and must never hold
    # the write lock (the database is shared with live runs). We therefore:
    #   (a) read the pending rows,
    #   (b) ask the provider, with no transaction open,
    #   (c) reconcile each row in its own short transaction, conditional on the
    #       row still being exactly as observed in (a).
    # If a concurrent run has advanced the row in the meantime, the stale
    # verdict is dropped instead of overwriting fresher truth.
    pending = store.pending_actions()
    observations: list[tuple[Any, dict[str, Any] | None, str | None]] = []
    for entry in pending:
        lookup: dict[str, Any] | None = None
        error: str | None = None
        try:
            lookup = adapters.find_action_result(entry.action_key)
        except Exception as exc:  # provider unreachable: decide nothing
            error = f"{type(exc).__name__}: {exc}"
            emit(
                "recovery.provider_lookup_failed",
                action_key=entry.action_key,
                error=error,
            )
        observations.append((entry, lookup, error))

    for entry, found, lookup_error in observations:
        if lookup_error is not None:
            # No evidence either way; leave the row untouched for the next sweep.
            report.actions_escalated.append(entry.action_key)
            item = store.add_review_item(
                account_id,
                reason="provider_lookup_failed",
                details={"action_key": entry.action_key, "error": lookup_error},
                task_id=entry.task_id,
            )
            emit("recovery.action_deferred", action_key=entry.action_key, item=item)
            continue

        if found:
            updated = store.reconcile_action_state(
                entry.action_key,
                expected_state=entry.state,
                expected_updated_at=entry.updated_at,
                new_state=LedgerState.SUCCEEDED,
                provider_id=found["provider_id"],
            )
            if not updated:
                emit("recovery.action_skipped_stale", action_key=entry.action_key)
                continue
            report.actions_confirmed.append(entry.action_key)
            # Bring the task, the message outcome and the trigger row in line
            # with the confirmed effect, in one short transaction.
            task = store.get_task(entry.task_id) or {}
            sched = store.get_scheduling_state(entry.task_id)
            open_rows = [
                e
                for e in store.open_dependent_actions(entry.task_id)
                if e.action_key != entry.action_key
            ]
            if found["kind"] == "create_event":
                store.upsert_scheduling_state(
                    task_id=entry.task_id,
                    account_id=account_id,
                    thread_id=task.get("thread_id", ""),
                    phase="BOOKED",
                    event_id=found["provider_id"],
                )
            status = (
                "AWAITING_CONFIRMATION"
                if (found["kind"] == "create_event" or open_rows or (sched and sched.get("phase") == "SELECTED"))
                else "COMPLETED"
            )
            if found["kind"] == "create_event" and status == "AWAITING_CONFIRMATION":
                reason = (
                    "calendar event confirmed with the provider after an interrupted"
                    " run; the confirmation message is still outstanding"
                )
            else:
                reason = "effect confirmed with the provider after an interrupted run"
            store.reconcile_outcome(
                task_id=entry.task_id,
                account_id=account_id,
                message_id=None,
                event_id=None,
                status=status,
                decision_reason=reason,
                refs=[f"{found['kind']}:{found['provider_id']}"],
            )
            emit(
                "recovery.action_confirmed",
                action_key=entry.action_key,
                provider_id=found["provider_id"],
                previous_state=entry.state,
                task_status=status,
            )
            continue


        if entry.state == LedgerState.PREPARED:
            # Reserved but never dispatched: provably no external effect, so the
            # quota slot is released. Still not retried automatically.
            updated = store.reconcile_action_state(
                entry.action_key,
                expected_state=entry.state,
                expected_updated_at=entry.updated_at,
                new_state=LedgerState.CANCELLED_BEFORE_DISPATCH,
            )
            if not updated:
                emit("recovery.action_skipped_stale", action_key=entry.action_key)
                continue
            report.actions_released.append(entry.action_key)
            emit("recovery.reservation_released", action_key=entry.action_key)
            continue

        # IN_FLIGHT / UNKNOWN with no provider evidence: a human decides.
        updated = store.reconcile_action_state(
            entry.action_key,
            expected_state=entry.state,
            expected_updated_at=entry.updated_at,
            new_state=LedgerState.UNKNOWN,
        )
        if not updated:
            emit("recovery.action_skipped_stale", action_key=entry.action_key)
            continue
        item = store.add_review_item(
            account_id,
            reason="unresolved_action_after_restart",
            details={"action_key": entry.action_key, "previous_state": entry.state},
            task_id=entry.task_id,
        )
        store.update_task(
            entry.task_id,
            status="OUTCOME_UNKNOWN",
            decision_reason=(
                "an action from an interrupted run could not be confirmed with the"
                f" provider; escalated as {item}, no automatic resend"
            ),
        )
        report.actions_escalated.append(entry.action_key)
        emit("recovery.action_escalated", action_key=entry.action_key, item=item)


    # --- 2. triggers that never reached update_task ---
    for ev in store.unfinished_events(account_id):
        store.complete_event(
            account_id,
            ev["event_id"],
            ev.get("task_id"),
            outcome_status="OUTCOME_UNKNOWN",
            phase="ABANDONED",
        )
        item = store.add_review_item(
            account_id,
            reason="interrupted_run",
            details={
                "event_id": ev["event_id"],
                "message_id": ev.get("message_id"),
                "received_at": ev.get("first_seen_at"),
            },
            thread_id=ev.get("thread_id"),
            task_id=ev.get("task_id"),
        )
        report.events_abandoned.append(ev["event_id"])
        emit("recovery.event_abandoned", event_id=ev["event_id"], item=item)

    emit("recovery.sweep", **report.as_dict())
    return report
