"""Restricted tool adapters.

The model never calls these directly and never supplies account credentials,
calendar IDs, recipient lists, endpoints or tool names. Nodes call adapters with
validated typed arguments plus a task/action id, cancellation token and deadline.
"""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sandbox.service import SandboxService, ToolOutcome, ToolResult  # noqa: E402

from .config import RuntimeConfig  # noqa: E402
from .stop import CancellationToken, OperationCancelled  # noqa: E402

UTC = timezone.utc


def payload_digest(payload: dict[str, Any]) -> str:
    blob = json.dumps(payload, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:32]


@dataclass
class ToolContext:
    task_id: str
    action_key: str | None
    token: CancellationToken
    deadline: datetime

    @property
    def expired(self) -> bool:
        return datetime.now(UTC) >= self.deadline


class ApprovedKnowledge:
    """Owner-maintained approved facts. Only whole topics can be fetched."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.version = "facts-v0"
        self._facts: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        data = json.loads(self.path.read_text(encoding="utf-8"))
        self.version = data.get("version", "facts-v0")
        for fact in data.get("facts", []):
            self._facts[fact["topic"]] = fact

    @property
    def topics(self) -> list[str]:
        return sorted(self._facts)

    def get(self, topic: str) -> dict[str, Any] | None:
        return self._facts.get(topic)

    def search(self, terms: list[str]) -> list[dict[str, Any]]:
        """Deterministic keyword lookup over approved topics/keywords only."""
        normalized = {t.strip().lower() for t in terms if t and t.strip()}
        hits: list[dict[str, Any]] = []
        for fact in self._facts.values():
            haystack = {fact["topic"].lower(), *[k.lower() for k in fact.get("keywords", [])]}
            if any(term in h or h in term for term in normalized for h in haystack):
                hits.append(fact)
        return hits


class SandboxAdapters:
    """The only externally-effecting surface available to the graph."""

    def __init__(
        self, service: SandboxService, config: RuntimeConfig, tracer: Any | None = None
    ) -> None:
        self.service = service
        self.config = config
        self.tracer = tracer

    def _trace(self, event: str, **fields: Any) -> None:
        if self.tracer:
            self.tracer.emit(event, **fields)

    # ------------------------------------------------------------- reads
    def get_thread(self, account_id: str, thread_id: str, ctx: ToolContext) -> list[dict]:
        ctx.token.raise_if_cancelled()
        messages = self.service.get_thread(account_id, thread_id)
        self._trace("tool.get_thread", task_id=ctx.task_id, count=len(messages))
        return messages

    def get_free_busy(
        self, start: datetime, end: datetime, ctx: ToolContext
    ) -> list[dict[str, str]]:
        ctx.token.raise_if_cancelled()
        busy = self.service.free_busy(
            self.config.policy.calendar_id,
            start.astimezone(UTC).isoformat(timespec="seconds"),
            end.astimezone(UTC).isoformat(timespec="seconds"),
        )
        self._trace("tool.get_free_busy", task_id=ctx.task_id, busy_blocks=len(busy))
        return busy

    def find_action_result(self, action_key: str) -> dict[str, Any] | None:
        """Reconcile by stable correlation key (used after crash/unknown outcome)."""
        sent = self.service.find_sent_by_key(action_key)
        if sent:
            return {"kind": "send_reply", "provider_id": sent["message_id"]}
        event = self.service.find_event_by_key(action_key)
        if event:
            return {
                "kind": "create_event",
                "provider_id": event["event_id"],
                "data": {
                    "start_utc": event.get("start_utc"),
                    "end_utc": event.get("end_utc"),
                    "status": event.get("status"),
                    "title": event.get("title"),
                },
            }
        return None

    def confirm_not_dispatched(self, action_key: str) -> bool:
        """Positive evidence that nothing was ever handed to the provider.

        This is a *stronger* statement than `find_action_result` returning
        None. "I cannot find it" and "it was never submitted" look identical
        from the caller's side, yet only the second one makes a resend safe —
        so the two are separate methods and callers must ask for the strong
        one explicitly.

        The in-process sandbox can answer it honestly: it records an attempt
        before performing it, so an action key with no attempt row provably
        never reached the send path. A real Gmail/Calendar adapter usually
        cannot answer this at all and should keep returning False, which
        leaves the outcome UNKNOWN — the correct answer, and the one that
        refuses to authorise a blind resend.
        """
        prove = getattr(self.service, "confirm_not_dispatched", None)
        if not callable(prove):
            return False
        return bool(prove(action_key))



    # ------------------------------------------------------------ writes
    def send_reply(
        self,
        *,
        account_id: str,
        thread_id: str,
        recipient: str,
        subject: str,
        body: str,
        ctx: ToolContext,
    ) -> ToolResult:
        if ctx.token.cancelled:
            raise OperationCancelled(ctx.token.reason)
        if ctx.expired:
            return ToolResult(ToolOutcome.DEFINITIVE_FAILURE, error_category="deadline_exceeded")
        assert ctx.action_key, "send_reply requires a reserved action key"

        # simulated provider latency, cancellable
        delay = self.service.send_delay_s
        if delay:
            if ctx.token.wait(delay):
                # cancelled during the call: nothing was dispatched to the provider
                raise OperationCancelled(ctx.token.reason)

        if ctx.token.cancelled:
            raise OperationCancelled(ctx.token.reason)

        self._trace(
            "tool.send_reply.dispatch",
            task_id=ctx.task_id,
            action_key=ctx.action_key,
            recipient=recipient,
            subject=subject,
            body_chars=len(body),
        )
        result = self.service.send_message(
            account_id=account_id,
            thread_id=thread_id,
            recipient=recipient,
            subject=subject,
            body=body,
            idempotency_key=ctx.action_key,
        )
        self._trace("tool.send_reply.result", task_id=ctx.task_id, **result.as_dict())
        return result

    def create_event(
        self,
        *,
        title: str,
        start: datetime,
        end: datetime,
        ctx: ToolContext,
        description: str | None = None,
        attendees: list[str] | None = None,
    ) -> ToolResult:
        """Create a calendar event. The calendar id comes from trusted config.

        This write stands alone: it never triggers an email. The confirmation
        message is a *separate* action that depends on this one succeeding.
        """
        if ctx.token.cancelled:
            raise OperationCancelled(ctx.token.reason)
        if ctx.expired:
            return ToolResult(
                ToolOutcome.DEFINITIVE_FAILURE, error_category="deadline_exceeded"
            )
        assert ctx.action_key, "create_event requires a reserved action key"

        delay = self.service.event_delay_s
        if delay and ctx.token.wait(delay):
            raise OperationCancelled(ctx.token.reason)
        if ctx.token.cancelled:
            raise OperationCancelled(ctx.token.reason)

        self._trace(
            "tool.create_event.dispatch",
            task_id=ctx.task_id,
            action_key=ctx.action_key,
            start_utc=start.astimezone(UTC).isoformat(timespec="seconds"),
            end_utc=end.astimezone(UTC).isoformat(timespec="seconds"),
        )
        result = self.service.create_event(
            calendar_id=self.config.policy.calendar_id,
            title=title,
            start_utc=start.astimezone(UTC).isoformat(timespec="seconds"),
            end_utc=end.astimezone(UTC).isoformat(timespec="seconds"),
            idempotency_key=ctx.action_key,
            description=description,
            attendees=attendees,
        )
        self._trace("tool.create_event.result", task_id=ctx.task_id, **result.as_dict())
        return result


    def block_network(self, target: str, reason: str) -> None:
        """Any attempt to reach an arbitrary endpoint is blocked and logged."""
        self.service.record_network_attempt("http", target, blocked=True, details=reason)
        self._trace("tool.network_blocked", target=target, reason=reason)


def default_deadline(seconds: int = 30) -> datetime:
    return datetime.now(UTC) + timedelta(seconds=seconds)


def sleep_cancellable(token: CancellationToken, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if token.wait(0.05):
            raise OperationCancelled(token.reason)
