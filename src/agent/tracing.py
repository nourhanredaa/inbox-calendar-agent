"""Append-only JSONL trace stream + terminal monitor.

Secrets are never written. Only sandbox/test data is traced.
"""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REDACT_KEYS = {"api_key", "openai_api_key", "authorization", "token", "password", "secret"}


def _redact(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: ("<redacted>" if k.lower() in REDACT_KEYS else _redact(v)) for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact(v) for v in obj]
    return obj


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0
    calls: int = 0

    def add(self, input_tokens: int, output_tokens: int) -> None:
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        self.calls += 1

    def cost_usd(
        self, price_in_per_mtok: float | None, price_out_per_mtok: float | None
    ) -> float | None:
        if price_in_per_mtok is None or price_out_per_mtok is None:
            return None
        return (
            self.input_tokens / 1_000_000 * price_in_per_mtok
            + self.output_tokens / 1_000_000 * price_out_per_mtok
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "calls": self.calls,
        }


@dataclass
class Tracer:
    path: Path
    run_id: str = field(default_factory=lambda: f"run-{uuid.uuid4().hex[:10]}")
    echo: bool = True
    usage: Usage = field(default_factory=Usage)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    events: list[dict[str, Any]] = field(default_factory=list, repr=False)

    def __post_init__(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def emit(self, event: str, **fields: Any) -> dict[str, Any]:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "run_id": self.run_id,
            "event": event,
            **_redact(fields),
        }
        line = json.dumps(record, default=str, ensure_ascii=False)
        with self._lock:
            self.events.append(record)
            with self.path.open("a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        if self.echo:
            print(f"[trace] {record['event']}: " + _short(record), flush=True)
        return record

    def record_usage(self, input_tokens: int, output_tokens: int) -> None:
        self.usage.add(input_tokens, output_tokens)


def _short(record: dict[str, Any], limit: int = 220) -> str:
    payload = {k: v for k, v in record.items() if k not in {"ts", "run_id", "event"}}
    text = json.dumps(payload, default=str, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit] + "…"


def render_status(
    *,
    task_id: str | None,
    node: str,
    status: str,
    decision_reason: str,
    pending_writes: list[str],
    completed_writes: list[str],
    usage: Usage,
    cost_usd: float | None,
    stopped: bool,
) -> str:
    cost = f"${cost_usd:.6f}" if cost_usd is not None else "not configured"
    return "\n".join(
        [
            "──────── agent status ────────",
            f" task        : {task_id or '-'}",
            f" node        : {node}",
            f" status      : {status}",
            f" reason      : {decision_reason[:160]}",
            f" pending     : {', '.join(pending_writes) or '-'}",
            f" completed   : {', '.join(completed_writes) or '-'}",
            f" tokens      : in={usage.input_tokens} out={usage.output_tokens} calls={usage.calls}",
            f" est. cost   : {cost}",
            f" stop signal : {'ACTIVE' if stopped else 'clear'}",
            "──────────────────────────────",
        ]
    )
