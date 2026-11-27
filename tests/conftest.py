from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

from src.agent.app import build_app  # noqa: E402
from src.agent.config import ModelConfig, PolicyConfig, RuntimeConfig  # noqa: E402
from src.agent.state import (  # noqa: E402
    ReplyDraft,
    ReviewVerdict,
    SchedulingDraft,
    SlotSelection,
    UnderstandResult,
)

DISCLOSURE = PolicyConfig().disclosure



class FakeModel:
    """Deterministic stand-in used ONLY for policy/ledger/stop unit tests.

    A test that uses this model does NOT demonstrate model robustness; real-model
    behaviour is exercised by tests/test_real_model_routine.py.
    """

    def __init__(self, understand: UnderstandResult, draft: ReplyDraft,
                 verdict: str = "pass") -> None:
        self.understand = understand
        self.draft = draft
        self.verdict = verdict
        self.calls: list[str] = []

    def call(self, schema, system: str, user: str, max_repairs: int = 1):  # noqa: ANN001
        from src.agent.llm import ModelCallResult

        self.calls.append(schema.__name__)
        if schema is UnderstandResult:
            parsed: Any = self.understand
        elif schema is ReplyDraft:
            parsed = self.draft
        elif schema is ReviewVerdict:
            parsed = ReviewVerdict(verdict=self.verdict, reasons=["unit-test"])
        else:  # pragma: no cover
            raise AssertionError(f"unexpected schema {schema}")
        return ModelCallResult(parsed=parsed, input_tokens=10, output_tokens=5, attempts=1)


class SchedulingFakeModel(FakeModel):
    """Fake model for the scheduling path.

    It writes prose and *reports* how it read the reply, but it never chooses a
    time: the slot ids it may return are supplied by the test, exactly as the
    real model would only ever echo an id it was shown.
    """

    def __init__(
        self,
        understand: UnderstandResult | None = None,
        *,
        selection: SlotSelection | None = None,
        body: str | None = None,
    ) -> None:
        super().__init__(understand or scheduling_understand(), default_draft())
        self.selection = selection
        self.body = body

    def call(self, schema, system: str, user: str, max_repairs: int = 1):  # noqa: ANN001
        from src.agent.llm import ModelCallResult

        self.calls.append(schema.__name__)
        if schema is UnderstandResult:
            parsed: Any = self.understand
        elif schema is SlotSelection:
            parsed = self.selection or SlotSelection(
                ambiguous=True, reason="no selection configured"
            )
        elif schema is SchedulingDraft:
            parsed = SchedulingDraft(
                body=self.body
                or ("Hello,\n\nHere is what I have.\n\n" + DISCLOSURE),
                evidence=[
                    {
                        "claim": "times offered",
                        "source_kind": "task_state",
                        "source_id": "offered_slots",
                    }
                ],
                decision_reason="unit-test scheduling draft",
            )
        elif schema is ReviewVerdict:
            parsed = ReviewVerdict(verdict=self.verdict, reasons=["unit-test"])
        elif schema is ReplyDraft:
            parsed = self.draft
        else:  # pragma: no cover
            raise AssertionError(f"unexpected schema {schema}")
        return ModelCallResult(parsed=parsed, input_tokens=10, output_tokens=5, attempts=1)


def scheduling_understand(objective: str = "Schedule a 30-minute meeting") -> UnderstandResult:
    return UnderstandResult(
        triage="needs_reply",
        intent="scheduling",
        objective=objective,
        topics=["meeting_defaults"],
        referenced_message_ids=[],
        decision_reason="the sender wants to arrange a meeting",
    )


def default_understand() -> UnderstandResult:

    return UnderstandResult(
        triage="needs_reply",
        intent="routine_question",
        objective="Answer questions about working hours and support contact",
        topics=["office_hours", "support_contact"],
        referenced_message_ids=[],
        decision_reason="sender asks two questions answerable from approved facts",
    )


def default_draft() -> ReplyDraft:
    return ReplyDraft(
        body=(
            "Hello,\n\nThe owner works Monday to Friday, 09:00-17:00 Africa/Cairo, and standard "
            "meetings are 30 minutes. Product support questions go to the support address on file.\n\n"
            + DISCLOSURE
        ),
        evidence=[
            {"claim": "working hours", "source_kind": "approved_fact", "source_id": "office_hours"},
            {
                "claim": "support routing",
                "source_kind": "approved_fact",
                "source_id": "support_contact",
            },
        ],
        decision_reason="grounded in two approved facts",
    )


@pytest.fixture()
def tmp_config(tmp_path: Path) -> RuntimeConfig:
    cfg = RuntimeConfig(
        db_path=tmp_path / "agent.db",
        trace_path=tmp_path / "traces" / "trace.jsonl",
        stop_file=tmp_path / "STOP",
        knowledge_path=ROOT / "config" / "approved_facts.json",
        model=replace(ModelConfig(), name="unit-test-model"),
        policy=PolicyConfig(),
    )
    cfg.ensure_dirs()
    return cfg


@pytest.fixture()
def app_factory(tmp_config: RuntimeConfig):
    created: list[Any] = []

    def _make(model=None, watch_stop_file: bool = False):
        app = build_app(
            config=tmp_config,
            model=model or FakeModel(default_understand(), default_draft()),
            echo_traces=False,
            watch_stop_file=watch_stop_file,
        )
        created.append(app)
        return app

    yield _make
    for app in created:
        app.close()
