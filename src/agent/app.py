"""Application wiring: build the runtime, compile the graph, run one event."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from langgraph.checkpoint.sqlite import SqliteSaver  # noqa: E402
import sqlite3  # noqa: E402

from sandbox.service import SandboxService  # noqa: E402

from .config import RuntimeConfig, load_config  # noqa: E402
from .graph import Runtime, build_graph  # noqa: E402
from .llm import StructuredModel  # noqa: E402
from .recovery import RecoveryReport, recover  # noqa: E402

from .stop import StopController  # noqa: E402
from .store import Store  # noqa: E402
from .tools import ApprovedKnowledge, SandboxAdapters  # noqa: E402
from .tracing import Tracer, render_status  # noqa: E402


@dataclass
class App:
    config: RuntimeConfig
    store: Store
    sandbox: SandboxService
    adapters: SandboxAdapters
    knowledge: ApprovedKnowledge
    tracer: Tracer
    stop: StopController
    runtime: Runtime
    graph: Any
    checkpoint_conn: Any

    def run_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Run one trigger.

        Each trigger gets its own checkpoint thread (thread + event id) so that
        state from a previous run can never leak into a new decision; cross-run
        duplicate protection lives in the durable store/ledger, not in the
        checkpointer.
        """
        checkpoint_thread = (
            f"{event['account_id']}::{event['thread_id']}::{event.get('event_id', '')}"
        )
        config = {
            "configurable": {"thread_id": checkpoint_thread},
            "recursion_limit": 25,
        }
        return self.graph.invoke({"event": event}, config=config)


    def recover(self) -> RecoveryReport:
        """Reconcile leftovers from interrupted runs. Never re-sends blindly."""
        return recover(
            self.store, self.adapters, self.config.policy.account_id, self.tracer
        )

    def status(self, state: dict[str, Any], node: str = "update_task") -> str:

        pending = [
            e.action_key for e in self.store.pending_actions()
        ]
        return render_status(
            task_id=state.get("task_id"),
            node=node,
            status=state.get("status", "?"),
            decision_reason=state.get("decision_reason", ""),
            pending_writes=pending,
            completed_writes=list(state.get("verified_result_refs") or []),
            usage=self.tracer.usage,
            cost_usd=self.tracer.usage.cost_usd(
                self.config.model.price_input_per_mtok,
                self.config.model.price_output_per_mtok,
            ),
            stopped=self.stop.token.cancelled,
        )

    def close(self) -> None:
        self.stop.stop_watching()
        self.store.close()
        self.sandbox.close()
        try:
            self.checkpoint_conn.close()
        except Exception:
            pass


def build_app(
    *,
    config: RuntimeConfig | None = None,
    model: StructuredModel | None = None,
    echo_traces: bool = True,
    watch_stop_file: bool = True,
    sandbox_db: Path | None = None,
    checkpoint_db: Path | None = None,
) -> App:
    cfg = config or load_config()
    cfg.ensure_dirs()

    store = Store(cfg.db_path)
    sandbox = SandboxService(sandbox_db or cfg.db_path.with_name("sandbox.db"))
    tracer = Tracer(path=cfg.trace_path, echo=echo_traces)
    adapters = SandboxAdapters(sandbox, cfg, tracer)
    knowledge = ApprovedKnowledge(cfg.knowledge_path)

    stop = StopController(stop_file=cfg.stop_file)
    stop.on_stop = lambda reason: tracer.emit("kill_switch.engaged", reason=reason)
    if watch_stop_file:
        stop.start()

    rt = Runtime(cfg, store, adapters, knowledge, tracer, stop, model=model)
    builder = build_graph(rt)

    cp_path = checkpoint_db or cfg.db_path.with_name("checkpoints.db")
    conn = sqlite3.connect(str(cp_path), check_same_thread=False)
    saver = SqliteSaver(conn)
    graph = builder.compile(checkpointer=saver)

    return App(
        config=cfg,
        store=store,
        sandbox=sandbox,
        adapters=adapters,
        knowledge=knowledge,
        tracer=tracer,
        stop=stop,
        runtime=rt,
        graph=graph,
        checkpoint_conn=conn,
    )
