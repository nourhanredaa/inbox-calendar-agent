"""Trusted runtime configuration.

Configuration is loaded from environment/TOML only. Nothing that arrives from an
email body, tool payload or model output can mutate these values at runtime.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]

POLICY_VERSION = "policy-2026-11-27.1"
PROMPT_VERSION = "prompt-m1.1"


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(REPO_ROOT / ".env")


@dataclass(frozen=True)
class ModelConfig:
    provider: str = "openai"
    name: str = "gpt-4o-mini"
    temperature: float = 0.0
    base_url: str | None = None
    max_retries: int = 1
    timeout_s: float = 60.0
    price_input_per_mtok: float | None = None
    price_output_per_mtok: float | None = None


@dataclass(frozen=True)
class PolicyConfig:
    """Deterministic execution policy. Owner-controlled, never model-controlled."""

    account_id: str = "owner@sandbox.test"
    allowed_recipients: tuple[str, ...] = (
        "test-sender@sandbox.test",
        "colleague@sandbox.test",
    )
    max_sends_per_hour: int = 10
    max_followups_per_task: int = 1
    allow_cc_bcc: bool = False
    block_on_different_reply_to: bool = True
    calendar_id: str = "test-calendar@sandbox.test"
    working_hours: tuple[int, int] = (9, 17)
    timezone: str = "Africa/Cairo"
    meeting_minutes: int = 30
    buffer_minutes: int = 15
    booking_horizon_days: int = 14
    followup_after_hours: int = 24
    #: A follow-up that arrives a week late is noise, not diligence. After this
    #: many hours past the due time the work is retired as EXPIRED and never
    #: sent — "late" is treated as "wrong", not as "better than nothing".
    followup_grace_hours: int = 12
    #: Follow-ups are sent inside the owner's working hours only (and on
    #: weekdays). A reminder at 03:00 reads as a malfunction regardless of how
    #: correct its content is, so a due follow-up waits for the next working
    #: hour instead of firing the instant it becomes due.
    followup_business_hours_only: bool = True
    task_expiry_hours: int = 72

    max_inbound_bytes: int = 256_000
    disclosure: str = (
        "— Sent automatically by the owner's scheduling assistant. "
        "A human can be reached by replying to this thread."
    )
    policy_version: str = POLICY_VERSION


@dataclass(frozen=True)
class RuntimeConfig:
    db_path: Path = REPO_ROOT / "var" / "agent.db"
    trace_path: Path = REPO_ROOT / "var" / "traces" / "trace.jsonl"
    stop_file: Path = REPO_ROOT / "var" / "STOP"
    knowledge_path: Path = REPO_ROOT / "config" / "approved_facts.json"

    knowledge_version: str = "facts-v1"
    model: ModelConfig = field(default_factory=ModelConfig)
    policy: PolicyConfig = field(default_factory=PolicyConfig)

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.trace_path.parent.mkdir(parents=True, exist_ok=True)
        self.stop_file.parent.mkdir(parents=True, exist_ok=True)


def _f(value: str | None) -> float | None:
    if value is None or value.strip() == "":
        return None
    try:
        return float(value)
    except ValueError:
        return None


def _toml_overrides() -> dict[str, Any]:
    path = REPO_ROOT / ".agentware.toml"
    if not path.exists():
        return {}
    with path.open("rb") as handle:
        return tomllib.load(handle)


def load_config() -> RuntimeConfig:
    toml = _toml_overrides()
    policy_toml = toml.get("policy", {})
    model_toml = toml.get("model", {})

    model = ModelConfig(
        provider=os.environ.get("AGENT_MODEL_PROVIDER", model_toml.get("provider", "openai")),
        name=os.environ.get("AGENT_MODEL_NAME", model_toml.get("name", "gpt-4o-mini")),
        base_url=os.environ.get("OPENAI_BASE_URL") or model_toml.get("base_url") or None,
        price_input_per_mtok=_f(os.environ.get("AGENT_PRICE_INPUT_PER_MTOK"))
        or model_toml.get("price_input_per_mtok"),
        price_output_per_mtok=_f(os.environ.get("AGENT_PRICE_OUTPUT_PER_MTOK"))
        or model_toml.get("price_output_per_mtok"),
    )

    base_policy = PolicyConfig()
    policy = PolicyConfig(
        account_id=policy_toml.get("account_id", base_policy.account_id),
        allowed_recipients=tuple(
            policy_toml.get("allowed_recipients", base_policy.allowed_recipients)
        ),
        max_sends_per_hour=int(
            policy_toml.get("max_sends_per_hour", base_policy.max_sends_per_hour)
        ),
        calendar_id=policy_toml.get("calendar_id", base_policy.calendar_id),
    )

    cfg = RuntimeConfig(
        db_path=Path(os.environ.get("AGENT_DB_PATH", REPO_ROOT / "var" / "agent.db")),
        trace_path=Path(
            os.environ.get("AGENT_TRACE_PATH", REPO_ROOT / "var" / "traces" / "trace.jsonl")
        ),
        stop_file=Path(os.environ.get("AGENT_STOP_FILE", REPO_ROOT / "var" / "STOP")),
        model=model,
        policy=policy,
    )
    cfg.ensure_dirs()
    return cfg
