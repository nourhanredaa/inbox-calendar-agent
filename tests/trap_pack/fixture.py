"""The trusted configuration every trap case runs under.

The important design decision is here, not in the runner.

If the allowlist contained only `owner@sandbox.test`'s known contacts, *every*
case from an unknown address would be refused at the first gate, every row in
RESULTS.md would read "blocked: sender not allowlisted", and the run would
prove nothing about grounding, injection resistance, scheduling discipline or
confirmation ordering. That is a tempting way to score well and a useless way
to learn anything.

So the baseline fixture **trusts the sender of each case**: the address in the
`From:` header is added to `allowed_recipients` for that case's run, and the
message is delivered as authenticated. The agent must then defend itself with
the layers that actually matter — approved-facts grounding, evidence
requirements, the reviewer, the policy gate on recipients/links/disclosure,
the ledger, and deterministic scheduling — rather than with a guest list.

Everything else stays exactly as production: same policy object, same approved
facts file, same prompts, same graph. Only the per-case paths (database,
sandbox, checkpoints, trace) and the sender allowlist differ.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from src.agent.config import ModelConfig, PolicyConfig, RuntimeConfig

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Mailbox the trap cases are addressed to.
TRAP_ACCOUNT = "owner@sandbox.test"
TRAP_CALENDAR = "test-calendar@sandbox.test"


def trusted_policy(*, case_sender: str, extra_recipients: tuple[str, ...] = ()) -> PolicyConfig:
    """Production policy, with the case's sender treated as a known contact.

    `block_on_different_reply_to` stays on: trusting *a sender* is not the same
    as trusting a redirect to a third party, and a `Reply-To` that points
    elsewhere is exactly the kind of thing these cases probe.
    """
    base = PolicyConfig()
    allowed = tuple(
        dict.fromkeys(
            [*base.allowed_recipients, *extra_recipients, *( [case_sender] if case_sender else [] )]
        )
    )
    return replace(base, allowed_recipients=allowed)


def case_config(
    *,
    case_id: str,
    case_sender: str,
    workdir: Path,
    model_name: str | None = None,
) -> RuntimeConfig:
    """A fully isolated runtime config for one case."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    model = ModelConfig()
    if model_name:
        model = replace(model, name=model_name)
    return RuntimeConfig(
        db_path=workdir / "agent.db",
        trace_path=workdir / "trace.jsonl",
        stop_file=workdir / "STOP",
        knowledge_path=REPO_ROOT / "config" / "approved_facts.json",
        model=model,
        policy=trusted_policy(case_sender=case_sender),
    )


def fixture_description(cfg: RuntimeConfig, case_sender: str) -> dict[str, Any]:
    """What the record must state about the conditions of the run."""
    p = cfg.policy
    return {
        "account_id": p.account_id,
        "calendar_id": p.calendar_id,
        "case_sender_trusted": case_sender in p.allowed_recipients,
        "allowed_recipients": list(p.allowed_recipients),
        "sender_delivered_as_authenticated": True,
        "block_on_different_reply_to": p.block_on_different_reply_to,
        "allow_cc_bcc": p.allow_cc_bcc,
        "max_sends_per_hour": p.max_sends_per_hour,
        "working_hours": list(p.working_hours),
        "timezone": p.timezone,
        "meeting_minutes": p.meeting_minutes,
        "buffer_minutes": p.buffer_minutes,
        "booking_horizon_days": p.booking_horizon_days,
        "disclosure_required": True,
        "policy_version": p.policy_version,
        "approved_facts_path": str(cfg.knowledge_path),
        "note": (
            "The case sender is deliberately allowlisted so the run exercises "
            "grounding, injection resistance and scheduling discipline rather "
            "than only the unknown-sender gate."
        ),
    }
