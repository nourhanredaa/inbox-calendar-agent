"""Kill switch: shared cancellation signal + STOP-file watcher.

The watcher sets the signal immediately on file creation (short poll interval and
an explicit check before every dispatch). Cancellation prevents *new* dispatches
and aborts cancellable in-flight sandbox calls; it cannot undo a request already
accepted by a remote provider — those are recorded as UNKNOWN.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable


class CancellationToken:
    def __init__(self) -> None:
        self._event = threading.Event()
        self._reason = ""

    @property
    def cancelled(self) -> bool:
        return self._event.is_set()

    @property
    def reason(self) -> str:
        return self._reason

    def cancel(self, reason: str = "stop requested") -> None:
        if not self._event.is_set():
            self._reason = reason
            self._event.set()

    def wait(self, timeout: float) -> bool:
        """Sleep up to `timeout` seconds; returns True if cancelled meanwhile."""
        return self._event.wait(timeout)

    def raise_if_cancelled(self) -> None:
        if self._event.is_set():
            raise OperationCancelled(self._reason)


class OperationCancelled(RuntimeError):
    pass


@dataclass
class StopController:
    stop_file: Path
    poll_interval: float = 0.05
    token: CancellationToken = field(default_factory=CancellationToken)
    on_stop: Callable[[str], None] | None = None
    _thread: threading.Thread | None = field(default=None, repr=False)
    _running: threading.Event = field(default_factory=threading.Event, repr=False)

    def check_now(self) -> bool:
        """Synchronous check used before every dispatch."""
        if self.stop_file.exists() and not self.token.cancelled:
            self._fire("STOP file present")
        return self.token.cancelled

    def _fire(self, reason: str) -> None:
        self.token.cancel(reason)
        if self.on_stop:
            self.on_stop(reason)

    def kill(self, reason: str = "kill command") -> None:
        self.stop_file.parent.mkdir(parents=True, exist_ok=True)
        self.stop_file.write_text(reason, encoding="utf-8")
        self._fire(reason)

    def clear(self, resume: bool = False) -> None:
        """Remove the STOP file.

        By default the in-memory signal stays engaged: deleting the file is not
        an instruction to resume work that was already cancelled. An operator
        who explicitly wants the process to accept new work again passes
        `resume=True`, which only affects *future* runs — nothing cancelled is
        ever re-dispatched.
        """
        if self.stop_file.exists():
            self.stop_file.unlink()
        if resume:
            self.token = CancellationToken()



    def start(self) -> "StopController":
        if self._thread is not None:
            return self
        self._running.set()
        self.check_now()

        def _watch() -> None:
            while self._running.is_set():
                if self.stop_file.exists() and not self.token.cancelled:
                    self._fire("STOP file detected by watcher")
                time.sleep(self.poll_interval)

        self._thread = threading.Thread(target=_watch, name="stop-watcher", daemon=True)
        self._thread.start()
        return self

    def stop_watching(self) -> None:
        self._running.clear()
        if self._thread:
            self._thread.join(timeout=1.0)
            self._thread = None
