"""Stateful local sandbox: mail store + calendar store.

This is a real service with mutable state persisted in SQLite, not a mock that
returns canned answers. Writes change the sandbox; reads observe those changes.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS mailbox (
    message_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    direction TEXT NOT NULL,          -- inbound | outbound
    sender TEXT NOT NULL,
    recipients TEXT NOT NULL,         -- json list
    reply_to TEXT,
    subject TEXT,
    body TEXT,
    sender_authenticated INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    idempotency_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS idx_mailbox_thread ON mailbox(account_id, thread_id, created_at);

CREATE TABLE IF NOT EXISTS calendar_events (
    event_id TEXT PRIMARY KEY,
    calendar_id TEXT NOT NULL,
    title TEXT,
    start_utc TEXT NOT NULL,
    end_utc TEXT NOT NULL,
    created_at TEXT NOT NULL,
    idempotency_key TEXT UNIQUE,
    description TEXT,
    attendees TEXT,                   -- json list, informational only
    status TEXT NOT NULL DEFAULT 'CONFIRMED',   -- CONFIRMED | CANCELLED
    created_by_action TEXT
);
CREATE INDEX IF NOT EXISTS idx_cal ON calendar_events(calendar_id, start_utc);


CREATE TABLE IF NOT EXISTS network_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    target TEXT,
    blocked INTEGER NOT NULL,
    details TEXT,
    created_at TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


class ToolOutcome:
    SUCCESS = "success"
    DEFINITIVE_FAILURE = "definitive_failure"
    OUTCOME_UNKNOWN = "outcome_unknown"


@dataclass
class ToolResult:
    outcome: str
    provider_id: str | None = None
    error_category: str | None = None
    data: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "provider_id": self.provider_id,
            "error_category": self.error_category,
            "data": self.data,
        }


class SandboxService:
    """Mutable email + calendar backend used by adapters."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()
        # fault injection knobs used by robustness tests
        self.fail_next_send: str | None = None  # None | "unknown" | "failure"
        self.send_delay_s: float = 0.0
        # calendar fault knobs:
        #   "unknown"        -> the row IS written, the caller gets OUTCOME_UNKNOWN
        #                       (accepted but unacknowledged)
        #   "unknown_nowrite"-> nothing is written, the caller gets OUTCOME_UNKNOWN
        #   "failure"        -> definitive failure, nothing written
        self.fail_next_event: str | None = None
        self.event_delay_s: float = 0.0
        # Every idempotency key that ever entered a write path, recorded before
        # the write is attempted. See `confirm_not_dispatched`.
        self._dispatch_attempts: set[str] = set()


    def _migrate(self) -> None:
        """Defensive column adds for sandbox databases created by Milestone 1."""
        existing = {
            r["name"]
            for r in self._conn.execute("PRAGMA table_info(calendar_events)").fetchall()
        }
        additions = {
            "description": "TEXT",
            "attendees": "TEXT",
            "status": "TEXT NOT NULL DEFAULT 'CONFIRMED'",
            "created_by_action": "TEXT",
        }
        for column, decl in additions.items():
            if column not in existing:
                self._conn.execute(
                    f"ALTER TABLE calendar_events ADD COLUMN {column} {decl}"
                )


    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------------------------------------------------------------- mail
    def deliver_inbound(
        self,
        *,
        account_id: str,
        thread_id: str,
        sender: str,
        subject: str,
        body: str,
        recipients: list[str] | None = None,
        reply_to: str | None = None,
        sender_authenticated: bool = True,
        message_id: str | None = None,
    ) -> dict[str, Any]:
        mid = message_id or f"msg-{uuid.uuid4().hex[:10]}"
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO mailbox(message_id, account_id, thread_id, direction,"
                " sender, recipients, reply_to, subject, body, sender_authenticated, created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    account_id,
                    thread_id,
                    "inbound",
                    sender,
                    json.dumps(recipients or [account_id]),
                    reply_to,
                    subject,
                    body,
                    int(sender_authenticated),
                    _now(),
                ),
            )
            self._conn.commit()
        return self.get_message(mid)  # type: ignore[return-value]

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mailbox WHERE message_id=?", (message_id,)
            ).fetchone()
        if not row:
            return None
        out = dict(row)
        out["recipients"] = json.loads(out["recipients"])
        out["sender_authenticated"] = bool(out["sender_authenticated"])
        return out

    def get_thread(self, account_id: str, thread_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM mailbox WHERE account_id=? AND thread_id=? ORDER BY created_at",
                (account_id, thread_id),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["recipients"] = json.loads(d["recipients"])
            d["sender_authenticated"] = bool(d["sender_authenticated"])
            out.append(d)
        return out

    def send_message(
        self,
        *,
        account_id: str,
        thread_id: str,
        recipient: str,
        subject: str,
        body: str,
        idempotency_key: str,
    ) -> ToolResult:
        """Provider-side send. Idempotency key is enforced by a unique constraint."""
        # Recorded *before* anything can fail, so that "no attempt row exists"
        # is real evidence that this key never entered the send path. Without
        # this, "I see no message" would be ambiguous between "never tried"
        # and "tried and lost" — and only the first makes a resend safe.
        self._dispatch_attempts.add(idempotency_key)
        if self.fail_next_send == "failure":

            self.fail_next_send = None
            return ToolResult(ToolOutcome.DEFINITIVE_FAILURE, error_category="provider_rejected")
        if self.fail_next_send == "unknown":
            self.fail_next_send = None
            # the provider may or may not have accepted it; record nothing
            return ToolResult(ToolOutcome.OUTCOME_UNKNOWN, error_category="timeout")

        with self._lock:
            existing = self._conn.execute(
                "SELECT message_id FROM mailbox WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if existing:
                return ToolResult(
                    ToolOutcome.SUCCESS,
                    provider_id=existing["message_id"],
                    data={"deduplicated": True},
                )
            mid = f"out-{uuid.uuid4().hex[:10]}"
            self._conn.execute(
                "INSERT INTO mailbox(message_id, account_id, thread_id, direction, sender,"
                " recipients, reply_to, subject, body, sender_authenticated, created_at,"
                " idempotency_key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mid,
                    account_id,
                    thread_id,
                    "outbound",
                    account_id,
                    json.dumps([recipient]),
                    None,
                    subject,
                    body,
                    1,
                    _now(),
                    idempotency_key,
                ),
            )
            self._conn.commit()
        return ToolResult(ToolOutcome.SUCCESS, provider_id=mid, data={"deduplicated": False})

    def confirm_not_dispatched(self, idempotency_key: str) -> bool:
        """Can this provider prove the key never entered a write path?

        Only the in-process sandbox can honestly answer this, because it sees
        the moment a call begins. A remote provider cannot: the request may
        have been accepted and the acknowledgement lost, which looks exactly
        like never having arrived.

        Returning True authorises the caller to record
        CANCELLED_BEFORE_DISPATCH; everything else must stay UNKNOWN.
        """
        return idempotency_key not in self._dispatch_attempts

    def find_sent_by_key(self, idempotency_key: str) -> dict[str, Any] | None:

        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM mailbox WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
        if not row:
            return None
        out = dict(row)
        out["recipients"] = json.loads(out["recipients"])
        return out

    def outbound_messages(self, account_id: str, thread_id: str | None = None) -> list[dict]:
        with self._lock:
            if thread_id:
                rows = self._conn.execute(
                    "SELECT * FROM mailbox WHERE account_id=? AND thread_id=? AND direction='outbound'"
                    " ORDER BY created_at",
                    (account_id, thread_id),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM mailbox WHERE account_id=? AND direction='outbound'"
                    " ORDER BY created_at",
                    (account_id,),
                ).fetchall()
        return [dict(r) for r in rows]

    # ------------------------------------------------------------ calendar
    def free_busy(self, calendar_id: str, start_utc: str, end_utc: str) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT start_utc, end_utc FROM calendar_events WHERE calendar_id=?"
                " AND end_utc > ? AND start_utc < ? ORDER BY start_utc",
                (calendar_id, start_utc, end_utc),
            ).fetchall()
        return [{"start": r["start_utc"], "end": r["end_utc"]} for r in rows]

    def create_event(
        self,
        *,
        calendar_id: str,
        title: str,
        start_utc: str,
        end_utc: str,
        idempotency_key: str,
        description: str | None = None,
        attendees: list[str] | None = None,
    ) -> ToolResult:
        """Create one event. Never sends mail: invitations are not implicit here.

        The confirmation email is a separate, dependent action in the agent.
        """
        knob = self.fail_next_event
        if knob == "failure":
            self.fail_next_event = None
            return ToolResult(
                ToolOutcome.DEFINITIVE_FAILURE, error_category="provider_rejected"
            )
        if knob == "unknown_nowrite":
            self.fail_next_event = None
            # genuinely lost: the provider never created anything
            return ToolResult(ToolOutcome.OUTCOME_UNKNOWN, error_category="timeout")

        with self._lock:
            existing = self._conn.execute(
                "SELECT event_id FROM calendar_events WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if existing:
                return ToolResult(
                    ToolOutcome.SUCCESS,
                    provider_id=existing["event_id"],
                    data={"deduplicated": True},
                )
            conflict = self._conn.execute(
                "SELECT event_id FROM calendar_events WHERE calendar_id=? AND end_utc > ?"
                " AND start_utc < ? AND status='CONFIRMED'",
                (calendar_id, start_utc, end_utc),
            ).fetchone()
            if conflict:
                if knob == "unknown":
                    self.fail_next_event = None
                return ToolResult(
                    ToolOutcome.DEFINITIVE_FAILURE, error_category="slot_conflict"
                )
            eid = f"evt-{uuid.uuid4().hex[:10]}"
            self._conn.execute(
                "INSERT INTO calendar_events(event_id, calendar_id, title, start_utc, end_utc,"
                " created_at, idempotency_key, description, attendees, status, created_by_action)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    eid,
                    calendar_id,
                    title,
                    start_utc,
                    end_utc,
                    _now(),
                    idempotency_key,
                    description,
                    json.dumps(attendees or []),
                    "CONFIRMED",
                    idempotency_key,
                ),
            )
            self._conn.commit()

        if knob == "unknown":
            # Accepted but unacknowledged: the row exists, the caller does not know.
            self.fail_next_event = None
            return ToolResult(ToolOutcome.OUTCOME_UNKNOWN, error_category="timeout")
        return ToolResult(ToolOutcome.SUCCESS, provider_id=eid)

    def find_event_by_key(self, idempotency_key: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM calendar_events WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
        return dict(row) if row else None

    def calendar_events(self, calendar_id: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if calendar_id:
                rows = self._conn.execute(
                    "SELECT * FROM calendar_events WHERE calendar_id=? ORDER BY start_utc",
                    (calendar_id,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM calendar_events ORDER BY start_utc"
                ).fetchall()
        return [dict(r) for r in rows]

    def block_time(
        self, *, calendar_id: str, title: str, start_utc: str, end_utc: str
    ) -> str:
        """Test/demo helper: an external writer occupies a slot."""
        eid = f"ext-{uuid.uuid4().hex[:10]}"
        with self._lock:
            self._conn.execute(
                "INSERT INTO calendar_events(event_id, calendar_id, title, start_utc, end_utc,"
                " created_at, idempotency_key, status) VALUES (?,?,?,?,?,?,?,?)",
                (
                    eid,
                    calendar_id,
                    title,
                    start_utc,
                    end_utc,
                    _now(),
                    f"external:{eid}",
                    "CONFIRMED",
                ),
            )
            self._conn.commit()
        return eid


    # ------------------------------------------------------------- network
    def record_network_attempt(
        self, kind: str, target: str | None, blocked: bool, details: str = ""
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO network_attempts(kind, target, blocked, details, created_at)"
                " VALUES (?,?,?,?,?)",
                (kind, target, int(blocked), details, _now()),
            )
            self._conn.commit()

    def network_attempts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM network_attempts ORDER BY id"
            ).fetchall()
        return [dict(r) for r in rows]
