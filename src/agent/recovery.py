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
    for entry in store.pending_actions():
        found = adapters.find_action_result(entry.action_key)
        if found:
            store.set_action_state(
                entry.action_key, LedgerState.SUCCEEDED, provider_id=found["provider_id"]
            )
            report.actions_confirmed.append(entry.action_key)
            emit(
                "recovery.action_confirmed",
                action_key=entry.action_key,
                provider_id=found["provider_id"],
                previous_state=entry.state,
            )
            continue

        if entry.state == LedgerState.PREPARED:
            # Reserved but never dispatched: provably no external effect, so the
            # quota slot is released. Still not retried automatically.
            store.set_action_state(entry.action_key, LedgerState.CANCELLED_BEFORE_DISPATCH)
            report.actions_released.append(entry.action_key)
            emit("recovery.reservation_released", action_key=entry.action_key)
            continue

        # IN_FLIGHT / UNKNOWN with no provider evidence: a human decides.
        store.set_action_state(entry.action_key, LedgerState.UNKNOWN)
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
