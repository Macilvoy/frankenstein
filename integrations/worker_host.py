"""Foreground process host for the reusable worker service.

The host owns OS signal integration and the supervisor thread. It does not
own ApplicationRuntime; callers must keep the runtime alive until run() exits.
"""
from __future__ import annotations

import math
import signal
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True, slots=True)
class WorkerHostResult:
    """Terminal result of a foreground worker host."""

    exit_code: int
    snapshot: dict[str, object]
    shutdown_requested: bool
    error: str | None = None
    shutdown_overdue: bool = False
    shutdown_elapsed_seconds: float | None = None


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
        on_shutdown_overdue: Callable[[dict[str, object]], None] | None = None,
        on_status: Callable[[dict[str, object]], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        status_interval_seconds: float = 5.0,
        shutdown_timeout_seconds: float = 60.0,
        install_signal_handlers: bool = True,
    ) -> WorkerHostResult:
        """Start, supervise, and gracefully drain until stopped or failed."""
        if (
            isinstance(shutdown_timeout_seconds, bool)
            or not isinstance(shutdown_timeout_seconds, (int, float))
            or not math.isfinite(shutdown_timeout_seconds)
            or shutdown_timeout_seconds <= 0
        ):
            raise ValueError("shutdown_timeout_seconds must be positive")
        if (isinstance(status_interval_seconds, bool) or not isinstance(status_interval_seconds, (int, float)) or not math.isfinite(status_interval_seconds) or status_interval_seconds <= 0):
            raise ValueError("status_interval_seconds must be positive")
        if should_stop is not None and not callable(should_stop):
            raise TypeError("should_stop must be callable")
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
            shutdown_started_at: float | None = None
            shutdown_overdue = False
            shutdown_elapsed: float | None = None
            overdue_callback_error: str | None = None
            status_callback_error: str | None = None
            control_callback_error: str | None = None
            next_status_at = time.monotonic()
            while not finished.wait(0.1):
                if should_stop is not None and control_callback_error is None:
                    try:
                        if should_stop():
                            stop_requested.set()
                    except Exception as exc:
                        control_callback_error = type(exc).__name__
                        stop_requested.set()
                if stop_requested.is_set() and not shutdown_requested:
                    shutdown_requested = True
                    shutdown_started_at = time.monotonic()
                    self._service.request_shutdown()
                if on_status is not None and status_callback_error is None and time.monotonic() >= next_status_at:
                    next_status_at = time.monotonic() + float(status_interval_seconds)
                    try:
                        health_method = getattr(self._service, "health_snapshot", None)
                        health = health_method() if callable(health_method) else None
                        status_snapshot = dict(self._service.snapshot())
                        if health is not None:
                            status_snapshot["health"] = health
                        on_status(status_snapshot)
                    except Exception as exc:
                        status_callback_error = type(exc).__name__
                        if not shutdown_requested:
                            shutdown_requested = True
                            shutdown_started_at = time.monotonic()
                            self._service.request_shutdown()
                if shutdown_started_at is not None and not shutdown_overdue:
                    shutdown_elapsed = max(0.0, time.monotonic() - shutdown_started_at)
                    if shutdown_elapsed >= float(shutdown_timeout_seconds):
                        shutdown_overdue = True
                        if on_shutdown_overdue is not None:
                            overdue_snapshot = dict(self._service.snapshot())
                            overdue_snapshot.update({
                                "shutdown_overdue": True,
                                "shutdown_elapsed_seconds": round(shutdown_elapsed, 3),
                                "shutdown_timeout_seconds": float(shutdown_timeout_seconds),
                                "shutdown_policy": "continue_draining",
                            })
                            try:
                                on_shutdown_overdue(overdue_snapshot)
                            except Exception as exc:
                                overdue_callback_error = type(exc).__name__

            supervisor.join()
            snapshot = thread_result.get("snapshot")
            if not isinstance(snapshot, dict):
                snapshot = self._service.snapshot()
            error = (
                thread_result.get("error")
                or status_callback_error
                or control_callback_error
            )
            if control_callback_error is not None:
                snapshot = dict(snapshot)
                snapshot["control_callback_error"] = control_callback_error
            if status_callback_error is not None:
                snapshot = dict(snapshot)
                snapshot["status_callback_error"] = status_callback_error
            if overdue_callback_error is not None:
                snapshot = dict(snapshot)
                snapshot["shutdown_overdue_callback_error"] = overdue_callback_error
            state = snapshot.get("state")
            can_exit = snapshot.get("can_exit") is True
            exit_code = 0 if state == "stopped" and can_exit and error is None else 1
            result = WorkerHostResult(
                exit_code=exit_code,
                snapshot=snapshot,
                shutdown_requested=shutdown_requested,
                error=error,
                shutdown_overdue=shutdown_overdue,
                shutdown_elapsed_seconds=(
                    round(max(0.0, time.monotonic() - shutdown_started_at), 3)
                    if shutdown_started_at is not None else None
                ),
            )
            if on_stopped is not None:
                on_stopped(result)
            return result
        finally:
            if install_signal_handlers:
                for signum, previous in previous_handlers.items():
                    signal.signal(signum, previous)
