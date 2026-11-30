"""SQLite persistence: tasks, processed events, action ledger, rate-limit quota.

The action ledger is intentionally separate from the LangGraph checkpointer: a
checkpoint alone cannot prevent duplicate external writes.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

UTC = timezone.utc


def now_utc() -> datetime:
    return datetime.now(UTC)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).isoformat(timespec="seconds")


SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    task_version INTEGER NOT NULL DEFAULT 1,
    objective TEXT,
    intent TEXT,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deadline TEXT,
    next_wake_at TEXT,
    decision_reason TEXT,
    policy_version TEXT,
    knowledge_version TEXT,
    state_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_tasks_thread ON tasks(account_id, thread_id, status);

-- Receipt of a trigger is recorded separately from its completion, so a crash
-- between the two is visible to the recovery sweep instead of looking "done".
CREATE TABLE IF NOT EXISTS processed_events (
    account_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    task_id TEXT,
    message_id TEXT,
    thread_id TEXT,
    phase TEXT NOT NULL DEFAULT 'RECEIVED',   -- RECEIVED | COMPLETED | ABANDONED
    run_id TEXT,
    outcome_status TEXT,
    first_seen_at TEXT NOT NULL,
    completed_at TEXT,
    PRIMARY KEY (account_id, event_id)
);
CREATE INDEX IF NOT EXISTS idx_events_phase ON processed_events(phase);

CREATE TABLE IF NOT EXISTS processed_messages (
    account_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    outcome_status TEXT,
    processed_at TEXT NOT NULL,
    PRIMARY KEY (account_id, task_id, message_id)
);

CREATE TABLE IF NOT EXISTS action_ledger (
    action_key TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    task_version INTEGER NOT NULL,
    action_kind TEXT NOT NULL,
    action_slot TEXT NOT NULL DEFAULT 'primary',
    proposal_version INTEGER NOT NULL,
    state TEXT NOT NULL,
    payload_digest TEXT,
    provider_id TEXT,
    error_category TEXT,
    depends_on TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    run_id TEXT
);
CREATE INDEX IF NOT EXISTS idx_ledger_state ON action_ledger(state);

-- Stable identity of an action within a task: a slot is minted once per logical
-- action (reply to message X, reschedule Y) and reused across runs/restarts, so
-- the ledger key never depends on a hard-coded version number.
CREATE TABLE IF NOT EXISTS action_identities (
    account_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    action_kind TEXT NOT NULL,
    intent_key TEXT NOT NULL,       -- e.g. the message being answered
    action_slot TEXT NOT NULL,
    proposal_version INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    PRIMARY KEY (account_id, task_id, action_kind, intent_key)
);


CREATE TABLE IF NOT EXISTS send_quota (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    action_key TEXT NOT NULL UNIQUE,
    reserved_at TEXT NOT NULL,
    released INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_quota_acct ON send_quota(account_id, reserved_at);

CREATE TABLE IF NOT EXISTS review_items (
    item_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    thread_id TEXT,
    task_id TEXT,
    reason TEXT NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL
);

-- Durable scheduling state for one task. `offer_version` is bumped only when a
-- *new* set of options is actually sent, so a reply can always be matched
-- against the options that were really offered (never "the latest guess").
CREATE TABLE IF NOT EXISTS scheduling_state (
    task_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    phase TEXT NOT NULL,              -- COLLECTING | OFFERED | SELECTED | BOOKED | CLARIFYING
    offer_version INTEGER NOT NULL DEFAULT 0,
    constraints_json TEXT,
    selected_slot_id TEXT,
    event_id TEXT,
    timezone TEXT,
    updated_at TEXT NOT NULL
);

-- Every option the agent actually put in an email, with the message it was sent
-- in. Selection is resolved against these rows only.
CREATE TABLE IF NOT EXISTS offered_slots (
    task_id TEXT NOT NULL,
    offer_version INTEGER NOT NULL,
    slot_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    offered_in_message_id TEXT,
    created_at TEXT NOT NULL,
    PRIMARY KEY (task_id, offer_version, slot_id)
);
CREATE INDEX IF NOT EXISTS idx_offers ON offered_slots(task_id, offer_version);

-- Work the agent intends to do *later*, written down before any timer exists.
-- The row, not an in-process timer, is the commitment: a restart loses every
-- timer and no timers survive a crash, but these rows do. Nothing here fires
-- on its own; a sweeper claims due rows and the normal policy gates still
-- apply when the work is actually done.
--
-- `dedupe_key` is what makes "at most one follow-up per thread" true across
-- restarts and across concurrent sweepers: it is UNIQUE, so a second attempt
-- to schedule the same intent is rejected by the database rather than by a
-- check that could race.
CREATE TABLE IF NOT EXISTS scheduled_work (
    work_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    kind TEXT NOT NULL,               -- follow_up
    dedupe_key TEXT NOT NULL UNIQUE,
    due_at TEXT NOT NULL,             -- UTC ISO; earliest moment it may run
    expires_at TEXT NOT NULL,         -- after this it is pointless, not late
    state TEXT NOT NULL,              -- PENDING | CLAIMED | DONE | CANCELLED | EXPIRED
    cancel_reason TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    claimed_by TEXT,
    claimed_at TEXT,
    -- The task version at the moment the work was scheduled. If the task has
    -- moved on, the follow-up is stale by definition and is dropped rather
    -- than sent against a world that changed.
    task_version_at_schedule INTEGER NOT NULL DEFAULT 0,
    payload TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sched_due ON scheduled_work(state, due_at);
CREATE INDEX IF NOT EXISTS idx_sched_task ON scheduled_work(task_id, state);

-- Serializes two tasks of the same process that aim at the same time on the
-- same calendar. The loser re-checks and re-plans; it never books.
CREATE TABLE IF NOT EXISTS calendar_locks (

    calendar_id TEXT NOT NULL,
    slot_id TEXT NOT NULL,
    task_id TEXT NOT NULL,
    start_utc TEXT NOT NULL DEFAULT '',
    end_utc TEXT NOT NULL DEFAULT '',
    acquired_at TEXT NOT NULL,
    PRIMARY KEY (calendar_id, slot_id)
);

"""




class LedgerState:
    PREPARED = "PREPARED"
    IN_FLIGHT = "IN_FLIGHT"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED_BEFORE_DISPATCH = "CANCELLED_BEFORE_DISPATCH"


@dataclass
class LedgerEntry:
    action_key: str
    state: str
    action_kind: str
    provider_id: str | None
    error_category: str | None
    task_id: str
    task_version: int
    proposal_version: int
    created_at: str
    updated_at: str
    depends_on: str | None = None

    @property
    def is_terminal_success(self) -> bool:

        return self.state == LedgerState.SUCCEEDED


class Store:
    """Thread-safe SQLite store."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        # One gate per task, created on demand. Keyed by task id so two
        # different conversations never wait on each other.
        self._task_locks: dict[str, threading.RLock] = {}
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30)

        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ------------------------------------------------------------------
    # Event deduplication
    # ------------------------------------------------------------------
    def claim_event(
        self,
        account_id: str,
        event_id: str,
        message_id: str | None,
        thread_id: str | None = None,
        run_id: str | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """Record receipt of a trigger.

        Returns (is_first_time, existing_row). Receipt only: the event stays in
        phase RECEIVED until `complete_event` is called, so a crash in between is
        detectable by the recovery sweep.
        """
        with self.tx() as conn:
            row = conn.execute(
                "SELECT * FROM processed_events WHERE account_id=? AND event_id=?",
                (account_id, event_id),
            ).fetchone()
            if row:
                return False, dict(row)
            conn.execute(
                "INSERT INTO processed_events(account_id, event_id, message_id, thread_id,"
                " phase, run_id, first_seen_at) VALUES (?,?,?,?,?,?,?)",
                (
                    account_id,
                    event_id,
                    message_id,
                    thread_id,
                    "RECEIVED",
                    run_id,
                    iso(now_utc()),
                ),
            )
            return True, None

    def complete_event(
        self,
        account_id: str,
        event_id: str,
        task_id: str | None,
        outcome_status: str | None,
        phase: str = "COMPLETED",
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE processed_events SET phase=?, task_id=COALESCE(?, task_id),"
                " outcome_status=?, completed_at=? WHERE account_id=? AND event_id=?",
                (phase, task_id, outcome_status, iso(now_utc()), account_id, event_id),
            )

    def unfinished_events(self, account_id: str | None = None) -> list[dict[str, Any]]:
        """Triggers received but never completed (process died mid-run)."""
        with self._lock:
            if account_id:
                rows = self._conn.execute(
                    "SELECT * FROM processed_events WHERE phase='RECEIVED' AND account_id=?"
                    " ORDER BY first_seen_at",
                    (account_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM processed_events WHERE phase='RECEIVED'"
                    " ORDER BY first_seen_at"
                ).fetchall()
        return [dict(r) for r in rows]


    def message_already_processed(self, account_id: str, task_id: str, message_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM processed_messages WHERE account_id=? AND task_id=? AND message_id=?",
                (account_id, task_id, message_id),
            ).fetchone()
        return row is not None

    def find_message_task(self, account_id: str, message_id: str) -> dict[str, Any] | None:
        """Return the task that already handled this message, with its outcome.

        The recorded outcome is returned verbatim; a redelivery must never
        upgrade a BLOCKED/CANCELLED/OUTCOME_UNKNOWN task into COMPLETED.
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT p.task_id AS task_id, p.outcome_status AS outcome_status,"
                " t.task_version AS task_version, t.status AS task_status,"
                " t.decision_reason AS decision_reason, t.state_json AS state_json"
                " FROM processed_messages p LEFT JOIN tasks t ON t.task_id = p.task_id"
                " WHERE p.account_id=? AND p.message_id=?",
                (account_id, message_id),
            ).fetchone()
        if not row:
            return None
        refs: list[str] = []
        action_key = None
        if row["state_json"]:
            try:
                blob = json.loads(row["state_json"])
                refs = blob.get("verified_result_refs") or []
                action_key = blob.get("action_key")
            except (ValueError, AttributeError):
                refs = []
        return {
            "task_id": row["task_id"],
            "task_version": row["task_version"] or 1,
            "status": row["outcome_status"] or row["task_status"] or "COMPLETED",
            "decision_reason": row["decision_reason"] or "",
            "action_key": action_key,
            "verified_result_refs": refs,
        }

    def mark_message_processed(
        self,
        account_id: str,
        task_id: str,
        message_id: str,
        outcome_status: str | None = None,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO processed_messages(account_id, task_id, message_id,"
                " outcome_status, processed_at) VALUES (?,?,?,?,?)"
                " ON CONFLICT(account_id, task_id, message_id) DO UPDATE SET"
                " outcome_status=excluded.outcome_status, processed_at=excluded.processed_at",
                (account_id, task_id, message_id, outcome_status, iso(now_utc())),
            )


    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------
    def find_active_tasks(self, account_id: str, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tasks WHERE account_id=? AND thread_id=?"
                " AND status NOT IN ('COMPLETED','EXPIRED','CANCELLED')"
                " ORDER BY created_at",
                (account_id, thread_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        return dict(row) if row else None

    def create_task(
        self,
        account_id: str,
        thread_id: str,
        objective: str,
        policy_version: str,
        knowledge_version: str,
        deadline: str | None = None,
    ) -> dict[str, Any]:
        task_id = f"task-{uuid.uuid4().hex[:12]}"
        ts = iso(now_utc())
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO tasks(task_id, account_id, thread_id, task_version, objective,"
                " status, created_at, updated_at, deadline, policy_version, knowledge_version)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    task_id,
                    account_id,
                    thread_id,
                    1,
                    objective,
                    "NEW",
                    ts,
                    ts,
                    deadline,
                    policy_version,
                    knowledge_version,
                ),
            )
        task = self.get_task(task_id)
        assert task is not None
        return task

    def update_task(self, task_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = iso(now_utc())
        if "state_json" in fields and not isinstance(fields["state_json"], str):
            fields["state_json"] = json.dumps(fields["state_json"], default=str)
        cols = ", ".join(f"{k}=?" for k in fields)
        with self.tx() as conn:
            conn.execute(f"UPDATE tasks SET {cols} WHERE task_id=?", (*fields.values(), task_id))

    def bump_task_version(self, task_id: str) -> int:
        with self.tx() as conn:
            conn.execute(
                "UPDATE tasks SET task_version = task_version + 1, updated_at=? WHERE task_id=?",
                (iso(now_utc()), task_id),
            )
            row = conn.execute(
                "SELECT task_version FROM tasks WHERE task_id=?", (task_id,)
            ).fetchone()
        return int(row["task_version"]) if row else 1

    # ------------------------------------------------------------------
    # Action ledger
    # ------------------------------------------------------------------
    @staticmethod
    def action_key(
        account_id: str,
        task_id: str,
        action_kind: str,
        proposal_version: int,
        action_slot: str = "primary",
    ) -> str:
        return f"{account_id}|{task_id}|{action_kind}|{action_slot}|v{proposal_version}"

    def action_identity(
        self, account_id: str, task_id: str, action_kind: str, intent_key: str
    ) -> dict[str, Any]:
        """Mint (or fetch) the durable slot for one logical action of a task.

        Two different actions inside the same task (e.g. a reply and a
        cancellation) get different slots and therefore different ledger keys.
        The same logical action across restarts resolves to the same slot.
        """
        with self.tx() as conn:
            row = conn.execute(
                "SELECT action_slot, proposal_version FROM action_identities"
                " WHERE account_id=? AND task_id=? AND action_kind=? AND intent_key=?",
                (account_id, task_id, action_kind, intent_key),
            ).fetchone()
            if row:
                return {
                    "action_slot": row["action_slot"],
                    "proposal_version": int(row["proposal_version"]),
                    "created": False,
                }
            slot = f"{action_kind}-{uuid.uuid4().hex[:8]}"
            conn.execute(
                "INSERT INTO action_identities(account_id, task_id, action_kind, intent_key,"
                " action_slot, proposal_version, created_at) VALUES (?,?,?,?,?,?,?)",
                (account_id, task_id, action_kind, intent_key, slot, 1, iso(now_utc())),
            )
            return {"action_slot": slot, "proposal_version": 1, "created": True}

    def bump_proposal_version(
        self, account_id: str, task_id: str, action_kind: str, intent_key: str
    ) -> int:
        """Only an explicit, human-visible revision may create a new attempt."""
        with self.tx() as conn:
            conn.execute(
                "UPDATE action_identities SET proposal_version = proposal_version + 1"
                " WHERE account_id=? AND task_id=? AND action_kind=? AND intent_key=?",
                (account_id, task_id, action_kind, intent_key),
            )
            row = conn.execute(
                "SELECT proposal_version FROM action_identities"
                " WHERE account_id=? AND task_id=? AND action_kind=? AND intent_key=?",
                (account_id, task_id, action_kind, intent_key),
            ).fetchone()
        return int(row["proposal_version"]) if row else 1


    def get_action(self, action_key: str) -> LedgerEntry | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM action_ledger WHERE action_key=?", (action_key,)
            ).fetchone()
        if not row:
            return None
        return LedgerEntry(
            action_key=row["action_key"],
            state=row["state"],
            action_kind=row["action_kind"],
            provider_id=row["provider_id"],
            error_category=row["error_category"],
            task_id=row["task_id"],
            task_version=row["task_version"],
            proposal_version=row["proposal_version"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            depends_on=row["depends_on"],
        )

    def reserve_action(

        self,
        *,
        account_id: str,
        task_id: str,
        task_version: int,
        action_kind: str,
        proposal_version: int,
        payload_digest: str,
        run_id: str,
        action_slot: str = "primary",
        depends_on: str | None = None,
        quota_limit: int | None = None,
        quota_window_minutes: int = 60,
    ) -> tuple[str, LedgerEntry | None, str]:
        """Atomically create the ledger row and (for sends) reserve quota.

        Returns (action_key, existing_entry_or_None, outcome) where outcome is
        one of: "reserved", "duplicate", "payload_mismatch", "quota_exceeded",
        "dependency_unmet".

        "payload_mismatch" means the same action identity was already reserved
        with *different* content. That is never silently re-sent: it means the
        proposal changed without an explicit revision and needs a human.

        "dependency_unmet" enforces the direction of the dependency: an action
        that depends on another (a confirmation email depending on the calendar
        event) cannot even be reserved until the dependency is SUCCEEDED. The
        reverse is never true — the event never waits for the email.
        """
        key = self.action_key(
            account_id, task_id, action_kind, proposal_version, action_slot
        )
        ts = iso(now_utc())
        with self.tx() as conn:
            if depends_on:
                dep = conn.execute(
                    "SELECT state FROM action_ledger WHERE action_key=?", (depends_on,)
                ).fetchone()
                if dep is None or dep["state"] != LedgerState.SUCCEEDED:
                    return key, None, "dependency_unmet"
            row = conn.execute(
                "SELECT * FROM action_ledger WHERE action_key=?", (key,)
            ).fetchone()

            if row:
                entry = LedgerEntry(
                    action_key=row["action_key"],
                    state=row["state"],
                    action_kind=row["action_kind"],
                    provider_id=row["provider_id"],
                    error_category=row["error_category"],
                    task_id=row["task_id"],
                    task_version=row["task_version"],
                    proposal_version=row["proposal_version"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                )
                stored_digest = row["payload_digest"]
                if stored_digest and stored_digest != payload_digest:
                    return key, entry, "payload_mismatch"
                return key, entry, "duplicate"


            if quota_limit is not None:
                window_start = iso(now_utc() - timedelta(minutes=quota_window_minutes))
                used = conn.execute(
                    "SELECT COUNT(*) AS c FROM send_quota WHERE account_id=? AND released=0"
                    " AND reserved_at >= ?",
                    (account_id, window_start),
                ).fetchone()["c"]
                if used >= quota_limit:
                    return key, None, "quota_exceeded"
                conn.execute(
                    "INSERT INTO send_quota(account_id, action_key, reserved_at) VALUES (?,?,?)",
                    (account_id, key, ts),
                )

            conn.execute(
                "INSERT INTO action_ledger(action_key, account_id, task_id, task_version,"
                " action_kind, action_slot, proposal_version, state, payload_digest, depends_on,"
                " created_at, updated_at, run_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    key,
                    account_id,
                    task_id,
                    task_version,
                    action_kind,
                    action_slot,
                    proposal_version,
                    LedgerState.PREPARED,
                    payload_digest,
                    depends_on,
                    ts,
                    ts,
                    run_id,
                ),
            )

        return key, None, "reserved"

    def reconcile_action_state(
        self,
        action_key: str,
        *,
        expected_state: str,
        expected_updated_at: str,
        new_state: str,
        provider_id: str | None = None,
        error_category: str | None = None,
    ) -> bool:
        """Compare-and-set for a ledger row, used by the recovery sweep.

        The provider lookup happens *outside* any SQLite transaction; by the time
        we come back the row may have been moved on by a live run. The write is
        therefore conditional on the row still being in the state (and at the
        revision) we observed. Returns True when the row was updated.
        """
        with self.tx() as conn:
            row = conn.execute(
                "SELECT state, updated_at FROM action_ledger WHERE action_key=?",
                (action_key,),
            ).fetchone()
            if not row:
                return False
            if row["state"] != expected_state or row["updated_at"] != expected_updated_at:
                return False
            conn.execute(
                "UPDATE action_ledger SET state=?, provider_id=COALESCE(?, provider_id),"
                " error_category=COALESCE(?, error_category), updated_at=? WHERE action_key=?",
                (new_state, provider_id, error_category, iso(now_utc()), action_key),
            )
            if new_state in (LedgerState.FAILED, LedgerState.CANCELLED_BEFORE_DISPATCH):
                conn.execute(
                    "UPDATE send_quota SET released=1 WHERE action_key=?", (action_key,)
                )
        return True

    def set_action_state(
        self,
        action_key: str,
        state: str,
        provider_id: str | None = None,
        error_category: str | None = None,
    ) -> None:

        with self.tx() as conn:
            conn.execute(
                "UPDATE action_ledger SET state=?, provider_id=COALESCE(?, provider_id),"
                " error_category=COALESCE(?, error_category), updated_at=? WHERE action_key=?",
                (state, provider_id, error_category, iso(now_utc()), action_key),
            )
            if state in (LedgerState.FAILED, LedgerState.CANCELLED_BEFORE_DISPATCH):
                conn.execute(
                    "UPDATE send_quota SET released=1 WHERE action_key=?", (action_key,)
                )

    def pending_actions(self) -> list[LedgerEntry]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT action_key FROM action_ledger WHERE state IN (?,?,?)",
                (LedgerState.PREPARED, LedgerState.IN_FLIGHT, LedgerState.UNKNOWN),
            ).fetchall()
        out = []
        for r in rows:
            entry = self.get_action(r["action_key"])
            if entry:
                out.append(entry)
        return out

    def sends_in_window(self, account_id: str, minutes: int = 60) -> int:
        window_start = iso(now_utc() - timedelta(minutes=minutes))
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM send_quota WHERE account_id=? AND released=0"
                " AND reserved_at >= ?",
                (account_id, window_start),
            ).fetchone()
        return int(row["c"])

    # ------------------------------------------------------------------
    # Scheduling state
    # ------------------------------------------------------------------
    def get_scheduling_state(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM scheduling_state WHERE task_id=?", (task_id,)
            ).fetchone()
        if not row:
            return None
        out = dict(row)
        if out.get("constraints_json"):
            try:
                out["constraints"] = json.loads(out["constraints_json"])
            except ValueError:
                out["constraints"] = None
        else:
            out["constraints"] = None
        return out

    def upsert_scheduling_state(
        self,
        *,
        task_id: str,
        account_id: str,
        thread_id: str,
        phase: str,
        constraints: dict[str, Any] | None = None,
        selected_slot_id: str | None = None,
        event_id: str | None = None,
        timezone_name: str | None = None,
    ) -> None:
        ts = iso(now_utc())
        blob = json.dumps(constraints, default=str) if constraints is not None else None
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO scheduling_state(task_id, account_id, thread_id, phase,"
                " offer_version, constraints_json, selected_slot_id, event_id, timezone,"
                " updated_at) VALUES (?,?,?,?,0,?,?,?,?,?)"
                " ON CONFLICT(task_id) DO UPDATE SET phase=excluded.phase,"
                " constraints_json=COALESCE(excluded.constraints_json, constraints_json),"
                " selected_slot_id=COALESCE(excluded.selected_slot_id, selected_slot_id),"
                " event_id=COALESCE(excluded.event_id, event_id),"
                " timezone=COALESCE(excluded.timezone, timezone),"
                " updated_at=excluded.updated_at",
                (
                    task_id,
                    account_id,
                    thread_id,
                    phase,
                    blob,
                    selected_slot_id,
                    event_id,
                    timezone_name,
                    ts,
                ),
            )

    def record_offer(
        self,
        *,
        task_id: str,
        account_id: str,
        thread_id: str,
        slots: list[dict[str, Any]],
        timezone_name: str,
        offered_in_message_id: str | None = None,
    ) -> int:
        """Persist the options that were actually offered; returns offer_version.

        The version is bumped here — at the moment options are committed to an
        outgoing message — and never when merely drafting, so a later reply is
        always matched against what the sender could really have seen.
        """
        ts = iso(now_utc())
        with self.tx() as conn:
            row = conn.execute(
                "SELECT offer_version FROM scheduling_state WHERE task_id=?", (task_id,)
            ).fetchone()
            version = (int(row["offer_version"]) if row else 0) + 1
            if row:
                conn.execute(
                    "UPDATE scheduling_state SET offer_version=?, phase='OFFERED',"
                    " timezone=COALESCE(?, timezone), updated_at=? WHERE task_id=?",
                    (version, timezone_name, ts, task_id),
                )
            else:
                conn.execute(
                    "INSERT INTO scheduling_state(task_id, account_id, thread_id, phase,"
                    " offer_version, timezone, updated_at) VALUES (?,?,?,?,?,?,?)",
                    (task_id, account_id, thread_id, "OFFERED", version, timezone_name, ts),
                )
            for slot in slots:
                conn.execute(
                    "INSERT OR REPLACE INTO offered_slots(task_id, offer_version, slot_id,"
                    " ordinal, start_utc, end_utc, offered_in_message_id, created_at)"
                    " VALUES (?,?,?,?,?,?,?,?)",
                    (
                        task_id,
                        version,
                        slot["slot_id"],
                        int(slot["ordinal"]),
                        slot["start_utc"],
                        slot["end_utc"],
                        offered_in_message_id,
                        ts,
                    ),
                )
        return version

    def attach_offer_message(
        self, task_id: str, offer_version: int, message_id: str
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE offered_slots SET offered_in_message_id=? WHERE task_id=?"
                " AND offer_version=?",
                (message_id, task_id, offer_version),
            )

    def offered_slots(
        self, task_id: str, offer_version: int | None = None
    ) -> list[dict[str, Any]]:
        """Options as actually sent. With no version, the latest *sent* offer."""
        with self._lock:
            if offer_version is None:
                row = self._conn.execute(
                    "SELECT offer_version FROM scheduling_state WHERE task_id=?", (task_id,)
                ).fetchone()
                if not row:
                    return []
                offer_version = int(row["offer_version"])
            rows = self._conn.execute(
                "SELECT * FROM offered_slots WHERE task_id=? AND offer_version=?"
                " ORDER BY ordinal",
                (task_id, offer_version),
            ).fetchall()
        return [dict(r) for r in rows]

    def all_offers(self, task_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM offered_slots WHERE task_id=? ORDER BY offer_version, ordinal",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def try_lock_slot(
        self,
        calendar_id: str,
        slot_id: str,
        task_id: str,
        start_utc: str = "",
        end_utc: str = "",
        buffer_minutes: int = 0,
    ) -> bool:
        """Claim a *time range* on a calendar, not merely a slot id.

        Two tasks can pick different `slot_id`s that nevertheless overlap (a
        30-minute meeting at 10:00 and another at 10:15, or two different
        durations starting at the same instant). Identity-only locking would
        let both through and produce a double booking. The claim is therefore
        an interval check inside one `IMMEDIATE` transaction: any existing lock
        whose [start, end) — widened by the policy buffer — intersects ours
        belongs to someone else, and we lose.
        """
        with self.tx() as conn:
            row = conn.execute(
                "SELECT task_id FROM calendar_locks WHERE calendar_id=? AND slot_id=?",
                (calendar_id, slot_id),
            ).fetchone()
            if row:
                return row["task_id"] == task_id

            if start_utc and end_utc:
                try:
                    start = datetime.fromisoformat(start_utc)
                    end = datetime.fromisoformat(end_utc)
                except ValueError:
                    start = end = None  # type: ignore[assignment]
                if start and end:
                    pad = timedelta(minutes=max(0, buffer_minutes))
                    lo = iso(start - pad)
                    hi = iso(end + pad)
                    clash = conn.execute(
                        "SELECT task_id FROM calendar_locks WHERE calendar_id=?"
                        " AND start_utc <> '' AND end_utc <> ''"
                        " AND start_utc < ? AND end_utc > ?",
                        (calendar_id, hi, lo),
                    ).fetchone()
                    if clash and clash["task_id"] != task_id:
                        return False

            conn.execute(
                "INSERT INTO calendar_locks(calendar_id, slot_id, task_id, start_utc,"
                " end_utc, acquired_at) VALUES (?,?,?,?,?,?)",
                (calendar_id, slot_id, task_id, start_utc, end_utc, iso(now_utc())),
            )
        return True

    def release_slot_lock(self, calendar_id: str, slot_id: str, task_id: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "DELETE FROM calendar_locks WHERE calendar_id=? AND slot_id=? AND task_id=?",
                (calendar_id, slot_id, task_id),
            )

    # ------------------------------------------------------------------
    # Scheduled work (durable timers)
    # ------------------------------------------------------------------
    def schedule_work(
        self,
        *,
        account_id: str,
        task_id: str,
        thread_id: str,
        kind: str,
        dedupe_key: str,
        due_at: datetime,
        expires_at: datetime,
        task_version: int,
        payload: dict[str, Any] | None = None,
    ) -> tuple[str | None, str]:
        """Write down an intention to act later. Returns (work_id, outcome).

        Outcome is "scheduled" or "duplicate". The uniqueness of `dedupe_key`
        is what prevents two follow-ups for the same thread, even if two
        processes decide to schedule one at the same moment: the second INSERT
        fails at the database level rather than depending on a read-then-write
        that could interleave.

        Nothing is promised about *when* this runs beyond "not before due_at".
        A timer is a wish; the row is the commitment.
        """
        ts = iso(now_utc())
        work_id = f"work-{uuid.uuid4().hex[:12]}"
        try:
            with self.tx() as conn:
                conn.execute(
                    "INSERT INTO scheduled_work(work_id, account_id, task_id, thread_id, kind,"
                    " dedupe_key, due_at, expires_at, state, task_version_at_schedule, payload,"
                    " created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        work_id,
                        account_id,
                        task_id,
                        thread_id,
                        kind,
                        dedupe_key,
                        iso(due_at),
                        iso(expires_at),
                        "PENDING",
                        int(task_version),
                        json.dumps(payload or {}, default=str),
                        ts,
                        ts,
                    ),
                )
        except sqlite3.IntegrityError:
            return None, "duplicate"
        return work_id, "scheduled"

    def due_work(
        self, now: datetime, *, kind: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        """PENDING rows whose time has come. Read-only; claiming is separate."""
        stamp = iso(now)
        sql = (
            "SELECT * FROM scheduled_work WHERE state='PENDING' AND due_at <= ?"
            + (" AND kind=?" if kind else "")
            + " ORDER BY due_at LIMIT ?"
        )
        args: tuple[Any, ...] = (stamp, kind, limit) if kind else (stamp, limit)
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [dict(r) for r in rows]

    def claim_work(self, work_id: str, worker_id: str, now: datetime) -> dict[str, Any] | None:
        """Take exclusive ownership of one due row, or return None.

        The state transition is the claim. Two sweepers racing for the same row
        both run this UPDATE, but only one changes a row, because the WHERE
        clause still requires state='PENDING' inside an IMMEDIATE transaction.
        Expiry is evaluated here too: work that is past its usefulness is
        retired rather than performed late.
        """
        with self.tx() as conn:
            row = conn.execute(
                "SELECT * FROM scheduled_work WHERE work_id=?", (work_id,)
            ).fetchone()
            if row is None or row["state"] != "PENDING":
                return None
            if iso(now) >= row["expires_at"]:
                conn.execute(
                    "UPDATE scheduled_work SET state='EXPIRED', cancel_reason=?, updated_at=?"
                    " WHERE work_id=? AND state='PENDING'",
                    ("expired_before_run", iso(now), work_id),
                )
                return None
            changed = conn.execute(
                "UPDATE scheduled_work SET state='CLAIMED', claimed_by=?, claimed_at=?,"
                " attempts=attempts+1, updated_at=? WHERE work_id=? AND state='PENDING'",
                (worker_id, iso(now), iso(now), work_id),
            ).rowcount
            if not changed:
                return None
            fresh = conn.execute(
                "SELECT * FROM scheduled_work WHERE work_id=?", (work_id,)
            ).fetchone()
        return dict(fresh) if fresh else None

    def finish_work(self, work_id: str, state: str, reason: str = "") -> None:
        with self.tx() as conn:
            conn.execute(
                "UPDATE scheduled_work SET state=?, cancel_reason=COALESCE(NULLIF(?,''),"
                " cancel_reason), updated_at=? WHERE work_id=?",
                (state, reason, iso(now_utc()), work_id),
            )

    def release_work(self, work_id: str) -> None:
        """Put a claimed row back. Used when a sweeper dies mid-flight: the
        attempt is already counted, so this cannot loop forever unnoticed."""
        with self.tx() as conn:
            conn.execute(
                "UPDATE scheduled_work SET state='PENDING', claimed_by=NULL, updated_at=?"
                " WHERE work_id=? AND state='CLAIMED'",
                (iso(now_utc()), work_id),
            )

    def cancel_work_for_task(
        self, task_id: str, reason: str, *, kind: str | None = None
    ) -> int:
        """Cancel outstanding work for a task. Returns how many rows were cancelled.

        Called when the sender replies, when the task completes, and when the
        task is cancelled. Cancelling is *always* safe: the worst case is a
        follow-up that is never sent, which is far better than one sent after
        the conversation moved on.
        """
        with self.task_gate(task_id), self.tx() as conn:
            # Taken under the task gate so that this cancellation and the
            # sweeper's final pre-dispatch re-read cannot interleave: whichever
            # happens first, the other sees the result.
            cur = conn.execute(
                "UPDATE scheduled_work SET state='CANCELLED', cancel_reason=?, updated_at=?"
                " WHERE task_id=? AND state IN ('PENDING','CLAIMED')"
                + (" AND kind=?" if kind else ""),
                (reason, iso(now_utc()), task_id, kind) if kind
                else (reason, iso(now_utc()), task_id),
            )
            return int(cur.rowcount)


    @contextmanager
    def task_gate(self, task_id: str) -> Iterator[None]:
        """Serialize the reply/follow-up decision for one task.

        Two decisions must never interleave: "an inbound reply has arrived, so
        withdraw the nudge" and "no reply has arrived, so send the nudge". Each
        is several statements long, so making each statement atomic is not
        enough — the pair has to be ordered as a whole.

        The gate is a process-local re-entrant lock, held for a few database
        statements and **never across a network call**: the sweeper releases it
        before touching the provider, so a hung mail server cannot block an
        inbound reply from being recorded.

        That scope is also the limit of the guarantee, and it is stated here
        rather than implied: this holds for **a single agent process** (any
        number of threads). Two OS processes sweeping the same database are
        still safe against double-sending — that comes from the `claim_work`
        transaction, not from this lock — but a reply recorded by process A
        microseconds before process B re-reads its row may lose that race. The
        supported deployment is therefore one sweeper process; `src/cli.py
        sweep` is a single process, and the README says so.
        """
        lock = self._task_locks.setdefault(task_id, threading.RLock())
        lock.acquire()
        try:
            yield
        finally:
            lock.release()

    def get_work(self, work_id: str) -> dict[str, Any] | None:

        """Read one scheduled-work row as it stands right now.

        Used immediately before dispatch: the sweeper holds a snapshot taken at
        claim time, and a reply processed in the meantime may have withdrawn the
        row. Re-reading is how "cancelled a second ago" beats "about to send".
        """
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM scheduled_work WHERE work_id=?", (work_id,)
            ).fetchone()
        return dict(row) if row else None

    def work_for_task(self, task_id: str) -> list[dict[str, Any]]:

        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM scheduled_work WHERE task_id=? ORDER BY created_at",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def stale_claimed_work(self, now: datetime, older_than_minutes: int = 15) -> list[dict]:
        """Rows claimed by a worker that then disappeared. The claim is not a
        lease we can trust forever, so the sweeper reclaims them."""
        cutoff = iso(now - timedelta(minutes=older_than_minutes))
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM scheduled_work WHERE state='CLAIMED' AND claimed_at < ?",
                (cutoff,),
            ).fetchall()
        return [dict(r) for r in rows]



    def open_dependent_actions(self, task_id: str) -> list[LedgerEntry]:
        """Actions of this task that are not terminal, or whose dependency
        succeeded while they themselves have not.

        A task with any of these must not be reported COMPLETED: the booking may
        exist while the confirmation has not been delivered yet.
        """
        with self._lock:
            rows = self._conn.execute(
                "SELECT action_key FROM action_ledger WHERE task_id=? AND state IN (?,?,?)",
                (task_id, LedgerState.PREPARED, LedgerState.IN_FLIGHT, LedgerState.UNKNOWN),
            ).fetchall()
        out: list[LedgerEntry] = []
        for r in rows:
            entry = self.get_action(r["action_key"])
            if entry:
                out.append(entry)
        return out

    def reconcile_outcome(
        self,
        *,
        task_id: str | None,
        account_id: str,
        message_id: str | None,
        event_id: str | None,
        status: str,
        decision_reason: str = "",
        refs: list[str] | None = None,
    ) -> None:
        """Bring task row, processed_messages and processed_events into one
        consistent outcome, in a single short transaction."""
        ts = iso(now_utc())
        with self.tx() as conn:
            if task_id:
                row = conn.execute(
                    "SELECT state_json FROM tasks WHERE task_id=?", (task_id,)
                ).fetchone()
                blob: dict[str, Any] = {}
                if row and row["state_json"]:
                    try:
                        blob = json.loads(row["state_json"])
                    except ValueError:
                        blob = {}
                merged = list(dict.fromkeys([*(blob.get("verified_result_refs") or []), *(refs or [])]))
                blob["verified_result_refs"] = merged
                conn.execute(
                    "UPDATE tasks SET status=?, decision_reason=COALESCE(NULLIF(?,''),"
                    " decision_reason), state_json=?, updated_at=? WHERE task_id=?",
                    (status, decision_reason, json.dumps(blob, default=str), ts, task_id),
                )
                if message_id:
                    conn.execute(
                        "INSERT INTO processed_messages(account_id, task_id, message_id,"
                        " outcome_status, processed_at) VALUES (?,?,?,?,?)"
                        " ON CONFLICT(account_id, task_id, message_id) DO UPDATE SET"
                        " outcome_status=excluded.outcome_status,"
                        " processed_at=excluded.processed_at",
                        (account_id, task_id, message_id, status, ts),
                    )
            if event_id:
                conn.execute(
                    "UPDATE processed_events SET phase='COMPLETED',"
                    " task_id=COALESCE(?, task_id), outcome_status=?, completed_at=?"
                    " WHERE account_id=? AND event_id=?",
                    (task_id, status, ts, account_id, event_id),
                )

    def bind_event_task(self, account_id: str, event_id: str, task_id: str) -> None:
        """Point the received trigger at its task before any action executes."""
        with self.tx() as conn:
            conn.execute(
                "UPDATE processed_events SET task_id=? WHERE account_id=? AND event_id=?",
                (task_id, account_id, event_id),
            )

    # ------------------------------------------------------------------
    # Local review items
    # ------------------------------------------------------------------


    def add_review_item(
        self,
        account_id: str,
        reason: str,
        details: dict[str, Any] | str,
        thread_id: str | None = None,
        task_id: str | None = None,
    ) -> str:
        item_id = f"review-{uuid.uuid4().hex[:10]}"
        payload = details if isinstance(details, str) else json.dumps(details, default=str)
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO review_items(item_id, account_id, thread_id, task_id, reason,"
                " details, created_at) VALUES (?,?,?,?,?,?,?)",
                (item_id, account_id, thread_id, task_id, reason, payload, iso(now_utc())),
            )
        return item_id

    def review_items(self, account_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if account_id:
                rows = self._conn.execute(
                    "SELECT * FROM review_items WHERE account_id=? ORDER BY created_at",
                    (account_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM review_items ORDER BY created_at"
                ).fetchall()
        return [dict(r) for r in rows]
