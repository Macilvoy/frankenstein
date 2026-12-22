"""In-process execution runtime hosted by an on-demand Windows supervisor.

This composes the owned child handle, concurrent redacted output pump, and
authenticated reconnect control plane. It is deliberately not a detached
launcher: a future bootstrap must provision the protected root, manifest,
capability, named-pipe identity, spool, and complete redaction context before
constructing this runtime.
"""
from __future__ import annotations

import threading
import time
from typing import Any


class WindowsSupervisorRuntimeError(RuntimeError):
    """The supervised execution could not complete with trustworthy state."""


class WindowsSupervisorExecutionRuntime:
    """Run one child while servicing authenticated worker reconnects."""

    def __init__(self, *, child: Any, output_pump: Any, control_plane: Any,
                 poll_interval: float = 0.05, on_started: Any | None = None,\n                 on_ready: Any | None = None) -> None:
        if not callable(getattr(child, "poll_exit_code", None)) or not callable(
            getattr(child, "cancel", None)
        ):
            raise TypeError("child must provide poll_exit_code() and cancel()")
        if not callable(getattr(output_pump, "start", None)) or not callable(
            getattr(output_pump, "wait", None)
        ):
            raise TypeError("output_pump must provide start() and wait()")
        if not callable(getattr(control_plane, "serve", None)):
            raise TypeError("control_plane must provide serve()")
        if (
            isinstance(poll_interval, bool)
            or not isinstance(poll_interval, (int, float))
            or poll_interval <= 0
            or poll_interval > 5
        ):
            raise ValueError("poll_interval must be between 0 and 5 seconds")
        if on_started is not None and not callable(on_started):
            raise TypeError("on_started must be callable when supplied")
        if on_ready is not None and not callable(on_ready):
            raise TypeError("on_ready must be callable when supplied")
        self._child = child
        self._on_started = on_started
        self._on_ready = on_ready
        self._pump = output_pump
        self._control = control_plane
        self._poll_interval = float(poll_interval)
        self._started = False
        self._lock = threading.Lock()
        self._serve_error: BaseException | None = None
        self._served = threading.Event()
        self._serve_thread: threading.Thread | None = None

    def _serve(self) -> None:
        try:
            self._control.serve()
        except BaseException as exc:
            self._serve_error = exc
            try:
                self._child.cancel()
            except Exception:
                pass
        finally:
            self._served.set()

    def run(self) -> int:
        """Start capture before serving; remain until worker acknowledges terminal.

        A pipe-service failure cancels the child and invalidates output capture.
        The runtime has no idle timeout and never infers completion from a
        disconnected worker.
        """
        with self._lock:
            if self._started:
                raise WindowsSupervisorRuntimeError("Execution runtime can only run once.")
            self._started = True

        self._pump.start()
        self._serve_thread = threading.Thread(
            target=self._serve,
            name="frank-supervisor-ipc-service",
            daemon=False,
        )
        self._serve_thread.start()

        # Readiness is emitted only after capture and reconnect IPC are live.\n        # The host has already persisted capability, manifest, and starting journal.\n        if self._on_ready is not None:\n            try:\n                self._on_ready()\n            except Exception as exc:\n                try:\n                    self._child.cancel()\n                except Exception:\n                    pass\n                raise WindowsSupervisorRuntimeError(\n                    "Execution could not publish durable supervisor readiness."\n                ) from exc\n\n        # Readiness is emitted only after capture and reconnect IPC are live.
        # The host has already persisted capability, manifest, and starting journal.
        if self._on_ready is not None:
            try:
                self._on_ready()
            except Exception as exc:
                try:
                    self._child.cancel()
                except Exception:
                    pass
                raise WindowsSupervisorRuntimeError(
                    "Execution could not publish durable supervisor readiness."
                ) from exc

        # This hook is the launch barrier for suspended native children. The
        # caller persists the immutable manifest and initial journal record
        # before run(); capture and reconnect IPC are live before it resumes
        # the child and records the running transition.
        if self._on_started is not None:
            try:
                self._on_started()
            except Exception as exc:
                try:
                    self._child.cancel()
                except Exception:
                    pass
                raise WindowsSupervisorRuntimeError(
                    "Execution could not cross the durable start barrier."
                ) from exc

        exit_code: int | None = None
        while exit_code is None:
            if self._serve_error is not None:
                try:
                    self._pump.wait(timeout=10)
                except Exception:
                    pass
                raise WindowsSupervisorRuntimeError(
                    "Authenticated worker control channel failed; execution was cancelled."
                ) from self._serve_error
            try:
                exit_code = self._child.poll_exit_code()
            except Exception as exc:
                try:
                    self._child.cancel()
                except Exception:
                    pass
                raise WindowsSupervisorRuntimeError(
                    "Could not inspect the owned child process."
                ) from exc
            if exit_code is None:
                time.sleep(self._poll_interval)

        try:
            self._pump.wait(timeout=None)
        except Exception as exc:
            try:
                self._child.cancel()
            except Exception:
                pass
            raise WindowsSupervisorRuntimeError(
                "Output capture did not finalize; execution cannot be acknowledged."
            ) from exc

        # Output is finalized and child exit is known. Keep the pipe service
        # alive until the worker has durably committed its terminal result and
        # sends ack_terminal. A worker disconnect does not release this wait.
        self._serve_thread.join()
        if self._serve_error is not None:
            raise WindowsSupervisorRuntimeError(
                "Worker control channel failed before terminal acknowledgement."
            ) from self._serve_error
        return exit_code
