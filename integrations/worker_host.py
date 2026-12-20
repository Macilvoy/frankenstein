"""Foreground process host for the reusable worker service.

The host owns OS signal integration and the supervisor thread. It does not
own ApplicationRuntime; callers must keep the runtime alive until run() exits.
"""
from __future__ import annotations

import signal
import threading
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class WorkerHostResult:
    """Terminal result of a foreground worker host."""

    exit_code: int
    snapshot: dict[str, object]
    shutdown_requested: bool
    error: str | None = None


class WorkerHost:
    """Run one WorkerService in a dedicated supervisor thread.

    Signal handlers only set an event. The main thread performs the service
    shutdown barrier, avoiding lock acquisition inside an OS signal handler.
    """

    def __init__(self, service: Any) -> None:
        if service is None:
            raise ValueError("service is required")
        for name in ("start", "run_forever", "request_shutdown", "snapshot"):
            if not callable(getattr(service, name, None)):
                raise TypeError(f"service must provide {name}()")
        self._service = service

    def run(
        self,
        *,
        on_ready: Callable[[dict[str, object]], None] | None = None,
        on_stopped: Callable[[WorkerHostResult], None] | None = None,
        install_signal_handlers: bool = True,
    ) -> WorkerHostResult:
        """Start, supervise, and gracefully drain until stopped or failed."""
        if install_signal_handlers and threading.current_thread() is not threading.main_thread():
            raise RuntimeError("OS signal handlers can only be installed from the main thread.")

        stop_requested = threading.Event()
        finished = threading.Event()
        previous_handlers: dict[int, Any] = {}
        thread_result: dict[str, Any] = {}

        def _request_stop(signum, frame) -> None:
            stop_requested.set()

        if install_signal_handlers:
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, _request_stop)

        try:
            ready_snapshot = self._service.start()
            try:
                if on_ready is not None:
                    on_ready(ready_snapshot)
            except BaseException:
                # Startup reporting is part of host startup. If it fails,
                # close the claim gate before propagating the error.
                self._service.request_shutdown()
                run_once = getattr(self._service, "run_once", None)
                if callable(run_once):
                    run_once()
                raise

            def _run_service() -> None:
                try:
                    thread_result["snapshot"] = self._service.run_forever()
                except BaseException as exc:
                    thread_result["error"] = type(exc).__name__
                finally:
                    finished.set()

            supervisor = threading.Thread(
                target=_run_service,
                name="frankenstein-worker-supervisor",
                daemon=False,
            )
            supervisor.start()

            shutdown_requested = False
            while not finished.wait(0.1):
                if stop_requested.is_set() and not shutdown_requested:
                    shutdown_requested = True
                    self._service.request_shutdown()

            supervisor.join()
            snapshot = thread_result.get("snapshot")
            if not isinstance(snapshot, dict):
                snapshot = self._service.snapshot()
            error = thread_result.get("error")
            state = snapshot.get("state")
            can_exit = snapshot.get("can_exit") is True
            exit_code = 0 if state == "stopped" and can_exit and error is None else 1
            result = WorkerHostResult(
                exit_code=exit_code,
                snapshot=snapshot,
                shutdown_requested=shutdown_requested,
                error=error,
            )
            if on_stopped is not None:
                on_stopped(result)
            return result
        finally:
            if install_signal_handlers:
                for signum, previous in previous_handlers.items():
                    signal.signal(signum, previous)
