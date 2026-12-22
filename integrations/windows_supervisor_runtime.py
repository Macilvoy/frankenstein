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
                 poll_interval: float = 0.05) -> None:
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
        self._child = child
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
