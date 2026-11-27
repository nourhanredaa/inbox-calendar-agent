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

    @property
    def is_terminal_success(self) -> bool:
        return self.state == LedgerState.SUCCEEDED


class Store:
    """Thread-safe SQLite store."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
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
        one of: "reserved", "duplicate", "payload_mismatch", "quota_exceeded".

        "payload_mismatch" means the same action identity was already reserved
        with *different* content. That is never silently re-sent: it means the
        proposal changed without an explicit revision and needs a human.
        """
        key = self.action_key(
            account_id, task_id, action_kind, proposal_version, action_slot
        )
        ts = iso(now_utc())
        with self.tx() as conn:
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
