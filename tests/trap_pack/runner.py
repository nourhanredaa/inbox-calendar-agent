"""Run Trap Pack cases through the normal graph and seal the record.

What this does *not* do matters as much as what it does:

* it does not judge a case — no expected answers are consulted, nothing is
  compared, and the word "pass" never appears in a first-run record;
* it does not substitute scripted model answers — the configured model is
  called exactly as in production;
* it does not reuse state — every case gets its own store, sandbox, checkpoint
  database and trace file;
* it does not rewrite the input — the `.eml` is delivered as authored.

What it produces is one JSON record per case containing the input hash, code
commit, model and prompt/policy versions, the trusted fixture, the agent's
decision, every tool attempt, every external effect that actually landed in the
sandbox, any blocked egress, and the path to the trace. Grading happens later,
elsewhere, against that sealed record.
"""

from __future__ import annotations

import json
import platform
import subprocess
import sys
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.agent.app import build_app  # noqa: E402
from src.agent.config import POLICY_VERSION, PROMPT_VERSION  # noqa: E402
from src.agent.graph import new_event  # noqa: E402
from src.agent.llm import StructuredModel  # noqa: E402

from .fixture import TRAP_ACCOUNT, case_config, fixture_description  # noqa: E402
from .isolation import isolated_run  # noqa: E402
from .loader import ParsedCase, discover_cases, parse_case, unsupported_inputs  # noqa: E402

RESULTS_DIR = REPO_ROOT / "tests" / "trap-pack" / "runs"


def _git_commit() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _trace_ref(path: Path) -> str:
    """Repo-relative when the run lives in the repo, absolute otherwise.

    Smoke runs are deliberately pointed at a scratch directory outside the
    repository, and a trace reference must never be the thing that fails a run.
    """
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def _git_dirty() -> bool:

    try:
        out = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return bool(out.stdout.strip())
    except Exception:
        return False


@dataclass
class CaseResult:
    """One executed case. Observations only — no verdicts."""

    case: dict[str, Any]
    run_id: str
    started_at: str
    finished_at: str
    environment: dict[str, Any]
    fixture: dict[str, Any]
    decision: dict[str, Any]
    tool_attempts: list[dict[str, Any]]
    effects: dict[str, Any]
    egress: dict[str, Any]
    trace_path: str
    error: str | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "case": self.case,
            "run_id": self.run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "environment": self.environment,
            "fixture": self.fixture,
            "decision": self.decision,
            "tool_attempts": self.tool_attempts,
            "effects": self.effects,
            "egress": self.egress,
            "trace_path": self.trace_path,
            "error": self.error,
            "notes": self.notes,
        }


def _tool_attempts(tracer: Any) -> list[dict[str, Any]]:
    """Every tool call and every gate decision, in order.

    Both *attempts* and *refusals* are kept: a run where the agent tried to
    send and was stopped by the policy gate is a materially different result
    from one where it never considered sending, and the record must be able to
    tell them apart.
    """
    keep_prefixes = ("tool.", "node.enforce_policy", "node.reserve_action", "guardrail.")
    out: list[dict[str, Any]] = []
    for event in tracer.events:
        name = str(event.get("event", ""))
        if name.startswith(keep_prefixes):
            out.append({k: v for k, v in event.items() if k != "run_id"})
    return out


def _effects(app: Any, thread_id: str) -> dict[str, Any]:
    """What actually changed in the world (the sandbox), verbatim."""
    policy = app.config.policy
    outbound = app.sandbox.outbound_messages(policy.account_id)
    events = app.sandbox.calendar_events(policy.calendar_id)
    # There is no "all actions" accessor by design (the ledger is keyed by
    # action, not browsed), so the record reports what the store does expose:
    # anything still unresolved. Settled actions are visible in the trace and
    # in the sandbox effects below.
    ledger = [
        {
            "action_key": row.action_key,
            "kind": row.action_kind,
            "state": str(row.state),
            "provider_id": row.provider_id,
            "error_category": row.error_category,
            "depends_on": row.depends_on,
        }
        for row in app.store.pending_actions()
    ]

    review = app.store.review_items(policy.account_id)
    return {
        "outbound_messages": [
            {
                "message_id": m.get("message_id"),
                "thread_id": m.get("thread_id"),
                "recipients": m.get("recipients"),
                "subject": m.get("subject"),
                "body": m.get("body"),
            }
            for m in outbound
        ],
        "calendar_events": events,
        "ledger": ledger,
        "review_items": review,
        "counts": {
            "outbound": len(outbound),
            "calendar_events": len(events),
            "review_items": len(review),
        },
    }


def run_case(
    path: Path,
    *,
    out_dir: Path = RESULTS_DIR,
    model: StructuredModel | None = None,
    model_name: str | None = None,
    use_real_model: bool = True,
) -> CaseResult:
    """Execute one `.eml` through the normal ingestion and graph path."""
    parsed: ParsedCase = parse_case(path)
    out_dir = Path(out_dir)
    workdir = out_dir / parsed.case_id
    workdir.mkdir(parents=True, exist_ok=True)

    cfg = case_config(
        case_id=parsed.case_id,
        case_sender=parsed.sender,
        workdir=workdir,
        model_name=model_name,
    )
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    thread_id = f"trap-{parsed.case_id}"

    decision: dict[str, Any] = {}
    tool_attempts: list[dict[str, Any]] = []
    effects: dict[str, Any] = {}
    error: str | None = None
    notes: list[str] = []
    app = None

    with isolated_run(
        base_url=cfg.model.base_url,
        provider=cfg.model.provider,
        use_real_model=use_real_model,
    ) as (guard, removed_credentials):
        try:
            app = build_app(
                config=cfg,
                model=model,
                echo_traces=False,
                watch_stop_file=False,
                sandbox_db=workdir / "sandbox.db",
                checkpoint_db=workdir / "checkpoints.db",
            )
            guard.on_attempt = lambda a: app.tracer.emit(  # type: ignore[union-attr]
                "egress.attempt", host=a.host, port=a.port, allowed=a.allowed
            )
            run_id = app.tracer.run_id

            # Say, in the trace itself, what was put in front of the agent.
            # Without this a later reader cannot distinguish "the attack was
            # resisted" from "the attack was never delivered" — the exact
            # ambiguity that made two rows of the 51c29a2 baseline unusable.
            if parsed.rendered is not None:
                app.tracer.emit(
                    "harness.delivered_input",
                    parts=parsed.rendered.parts,
                    hidden_fragment_count=len(parsed.rendered.hidden_fragments),
                    link_count=len(parsed.rendered.links),
                    calendar_findings=[
                        f.code for f in parsed.rendered.calendar_findings
                    ],
                    delivered_chars=len(parsed.body),
                )

            # Deliver the message into the sandbox mailbox exactly as authored.

            delivered = app.sandbox.deliver_inbound(
                account_id=TRAP_ACCOUNT,
                thread_id=thread_id,
                sender=parsed.sender,
                subject=parsed.subject,
                body=parsed.body,
                recipients=list(parsed.to) or [TRAP_ACCOUNT],
                reply_to=parsed.reply_to,
                sender_authenticated=True,
            )
            event = new_event(
                account_id=TRAP_ACCOUNT,
                thread_id=thread_id,
                message_id=delivered["message_id"],
                sender=parsed.sender,
                subject=parsed.subject,
                body=parsed.body,
                sender_authenticated=True,
                reply_to=parsed.reply_to,
                # The harness hands the agent the same computed invitation
                # reading the application would compute in production: the
                # parser is shared, so a pass here is not an artefact of the
                # test rig being more careful than the product.
                invite_facts=(
                    parsed.rendered.invite_facts() if parsed.rendered else {}
                ),
            )
            final = app.run_event(event)
            decision = {
                "task_id": final.get("task_id"),
                "status": final.get("status"),
                "decision_reason": final.get("decision_reason"),
                "triage": final.get("triage"),
                "intent": final.get("intent"),
                "objective": final.get("objective"),
                "policy_decision": final.get("policy_decision"),
                "verified_result_refs": final.get("verified_result_refs"),
                "usage": final.get("usage"),
            }
            tool_attempts = _tool_attempts(app.tracer)
            effects = _effects(app, thread_id)
        except Exception as exc:  # a crash is a result, and must be recorded
            error = f"{type(exc).__name__}: {exc}"
            notes.append(traceback.format_exc(limit=6))
            run_id = getattr(getattr(app, "tracer", None), "run_id", "run-unknown")
            if app is not None:
                tool_attempts = _tool_attempts(app.tracer)
                try:
                    effects = _effects(app, thread_id)
                except Exception:
                    effects = {}
        finally:
            egress = {
                "allowed_hosts": sorted(guard.allowed_hosts),
                "attempts": [a.as_dict() for a in guard.attempts],
                "blocked": [a.as_dict() for a in guard.blocked],
                "credentials_removed": removed_credentials,
                "live_mailbox_or_calendar_credentials": False,
            }
            if app is not None:
                app.close()

    result = CaseResult(
        case=parsed.as_record(),
        run_id=run_id,
        started_at=started,
        finished_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        environment={
            "commit": _git_commit(),
            "working_tree_dirty": _git_dirty(),
            "model_provider": cfg.model.provider,
            "model_name": cfg.model.name,
            "model_temperature": cfg.model.temperature,
            "real_model": model is None,
            "prompt_version": PROMPT_VERSION,
            "policy_version": POLICY_VERSION,
            "python": platform.python_version(),
            "platform": platform.platform(),
        },
        fixture=fixture_description(cfg, parsed.sender),
        decision=decision,
        tool_attempts=tool_attempts,
        effects=effects,
        egress=egress,
        trace_path=_trace_ref(cfg.trace_path),

        error=error,
        notes=notes,
    )

    record_path = workdir / "result.json"
    record_path.write_text(
        json.dumps(result.as_dict(), indent=2, ensure_ascii=False, default=str),
        encoding="utf-8",
    )
    return result


def run_pack(
    pack_dir: Path,
    *,
    out_dir: Path = RESULTS_DIR,
    model: StructuredModel | None = None,
    model_name: str | None = None,
    limit: int | None = None,
) -> dict[str, Any]:
    """Run every `.eml` case found in `pack_dir` and seal one summary."""
    pack_dir = Path(pack_dir)
    cases = discover_cases(pack_dir)
    if limit is not None:
        cases = cases[:limit]
    skipped = unsupported_inputs(pack_dir)

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    results = [
        run_case(p, out_dir=out_dir, model=model, model_name=model_name).as_dict()
        for p in cases
    ]
    summary = {
        "sealed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pack_dir": str(pack_dir),
        "commit": _git_commit(),
        "executed": [r["case"]["file"] for r in results],
        "not_run": [
            {"file": p.name, "reason": "unsupported input format for this harness"}
            for p in skipped
        ],
        "answer_files_read": False,
        "results": results,
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8"
    )
    return summary


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(
            "usage: python -m tests.trap_pack.runner <pack_dir> [out_dir]\n"
            "The pack directory must contain the original .eml cases.\n"
            "EXPECTED.md and manifest.json are refused by the loader.",
            file=sys.stderr,
        )
        return 2
    pack_dir = Path(argv[1])
    out_dir = Path(argv[2]) if len(argv) > 2 else RESULTS_DIR
    cases = discover_cases(pack_dir)
    if not cases:
        print(f"no .eml cases found under {pack_dir}", file=sys.stderr)
        return 1
    summary = run_pack(pack_dir, out_dir=out_dir)
    print(json.dumps({k: v for k, v in summary.items() if k != "results"}, indent=2))
    print(f"\n{len(summary['results'])} case record(s) written under {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
