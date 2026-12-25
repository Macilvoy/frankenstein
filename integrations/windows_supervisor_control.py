"""Execution control plane joining authenticated IPC to redacted capture.

This is the in-process runtime hosted by the separately launched supervisor
process. It accepts an already-started child backend; process creation,
protected launch descriptors, manifest persistence, and host bootstrap remain
separate trust-boundary work.
"""
from __future__ import annotations

import base64
import json
import threading
from typing import Any

from integrations.windows_process_supervision import SupervisorRequest
from integrations.windows_supervisor_capture import RedactedOutputSpool


class SupervisorControlPlaneError(RuntimeError):
    """The execution control plane cannot safely satisfy a request."""


class WindowsSupervisorControlPlane:
    """Serve status, bounded output, cancellation, and terminal acknowledgement.

    The child backend must retain ownership of the native process handle and
    expose poll_exit_code() and cancel(). Output bytes are fed to the supplied
    RedactedOutputSpool by the host's pipe-reader thread.
    """

    def __init__(self, *, pipe_service: Any, child: Any, capture: RedactedOutputSpool,
                 persist_terminal_ack: Any | None = None) -> None:
        if not callable(getattr(child, "poll_exit_code", None)) or not callable(
            getattr(child, "cancel", None)
        ):
            raise TypeError("child must provide poll_exit_code() and cancel()")
        if not isinstance(capture, RedactedOutputSpool):
            raise TypeError("capture must be a RedactedOutputSpool")
        if not callable(getattr(pipe_service, "serve", None)):
            raise TypeError("pipe_service must provide serve()")
        if persist_terminal_ack is not None and not callable(persist_terminal_ack):
            raise TypeError("persist_terminal_ack must be callable")
        self._pipe_service = pipe_service
        self._persist_terminal_ack = persist_terminal_ack
        self._child = child
        self._capture = capture
        self._lock = threading.RLock()
        self._acknowledged = False
        self._cancel_requested = False

    def _exit_code(self) -> int | None:
        value = self._child.poll_exit_code()
        if value is not None and type(value) is not int:
            raise SupervisorControlPlaneError("Child returned an invalid exit code.")
        return value

    def _terminal(self) -> bool:
        return self._exit_code() is not None and self._capture.terminal and not self._capture.failed

    @staticmethod
    def _encode(value: dict[str, Any]) -> bytes:
        try:
            return json.dumps(
                value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ).encode("ascii")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise SupervisorControlPlaneError("Control response could not be encoded.") from exc

    def handle(self, request: SupervisorRequest) -> bytes:
        if not isinstance(request, SupervisorRequest):
            raise TypeError("request must be a SupervisorRequest")
        with self._lock:
            if self._acknowledged:
                raise SupervisorControlPlaneError("Execution is already acknowledged.")
            if request.operation == "status":
                exit_code = self._exit_code()
                if exit_code is None:
                    state = "running"
                elif self._capture.failed:
                    state = "uncertain"
                elif self._capture.terminal:
                    state = "terminal"
                else:
                    state = "output_draining"
                return self._encode({
                    "state": state,
                    "exit_code": exit_code,
                    "capture_sequence": self._capture.capture_sequence,
                    "cancel_requested": self._cancel_requested,
                })

            if request.operation == "read_output":
                assert request.after_sequence is not None and request.max_bytes is not None
                batch = self._capture.read_after(
                    request.after_sequence, max_bytes=request.max_bytes
                )
                return self._encode({
                    "after_sequence": batch.after_sequence,
                    "through_sequence": batch.through_sequence,
                    "payload_base64": base64.b64encode(batch.payload).decode("ascii"),
                    "terminal": batch.terminal,
                })

            if request.operation == "cancel":
                if self._exit_code() is None:
                    self._child.cancel()
                    self._cancel_requested = True
                return self._encode({
                    "cancel_requested": self._cancel_requested,
                    "state": "terminal" if self._terminal() else "cancelling",
                })

            if request.operation == "ack_terminal":
                if not self._terminal():
                    return self._encode({
                        "acknowledged": False,
                        "stage": "terminal_check",
                        "error_type": "SupervisorControlPlaneError",
                        "error_code": "terminal_not_ready",
                    })
                if self._persist_terminal_ack is None:
                    return self._encode({
                        "acknowledged": False,
                        "stage": "persistence_callback",
                        "error_type": "SupervisorControlPlaneError",
                        "error_code": "callback_unavailable",
                    })
                try:
                    persisted = self._persist_terminal_ack()
                except Exception as exc:
                    # Return bounded diagnostic metadata over the authenticated
                    # pipe. Never forward exception messages or database details.
                    return self._encode({
                        "acknowledged": False,
                        "stage": "persist_terminal_ack",
                        "error_type": type(exc).__name__[:80],
                        "error_code": getattr(exc, "code", "persistence_failed")
                        if getattr(exc, "code", None) in {
                            "task_attempt_missing", "attempt_not_current",
                            "task_attempt_not_terminal", "execution_id_mismatch",
                            "conflicting_ack", "capture_not_finalized",
                            "reconciliation_failed", "terminal_precondition_failed",
                            "journal_discovery_failed", "journal_directory_verify_failed",
                            "journal_enumeration_failed", "journal_record_verification_failed",
                            "journal_terminal_append_failed",
                            "journal_digest_failed", "postgres_reconciliation_failed",
                        } else "persistence_failed",
                    })
                if persisted is not True:
                    return self._encode({
                        "acknowledged": False,
                        "stage": "persistence_confirmation",
                        "error_type": "SupervisorControlPlaneError",
                        "error_code": "confirmation_missing",
                    })
                self._acknowledged = True
                return self._encode({"acknowledged": True})

            raise SupervisorControlPlaneError("Unsupported supervisor operation.")

    @property
    def terminal_acknowledged(self) -> bool:
        with self._lock:
            return self._acknowledged

    def wait_until_listening(self, timeout: float = 10.0) -> None:
        """Wait until the OS named-pipe endpoint exists for worker reconnect."""
        event = getattr(self._pipe_service, "ready_event", None)
        if event is None or not callable(getattr(event, "wait", None)):
            raise SupervisorControlPlaneError("Supervisor pipe service has no listening readiness signal.")
        if not event.wait(timeout):
            raise SupervisorControlPlaneError("Supervisor named-pipe endpoint did not become available.")

    def serve(self) -> int:
        """Remain available across worker reconnects until terminal acknowledgement."""
        return self._pipe_service.serve(
            self.handle,
            terminal_acknowledged=lambda: self.terminal_acknowledged,
        )
