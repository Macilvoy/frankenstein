"""Worker-side authenticated client for a detached Windows supervisor.

The client intentionally exposes only bounded status/output, cancellation, and
terminal acknowledgement. It never exposes a process-launch or PID-control
operation; the detached supervisor retains native process ownership.
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from dataclasses import dataclass
from typing import Any, Callable

from integrations.windows_process_supervision import (
    MAX_OUTPUT_READ_BYTES,
    SupervisorRequest,
)
from integrations.windows_supervisor_ipc import WindowsSupervisorPipeClient


class WindowsSupervisorClientError(RuntimeError):
    """An authenticated supervisor response was invalid or unavailable."""


@dataclass(frozen=True, slots=True)
class SupervisorRemoteStatus:
    state: str
    exit_code: int | None
    capture_sequence: int
    cancel_requested: bool


@dataclass(frozen=True, slots=True)
class SupervisorOutputBatch:
    after_sequence: int
    through_sequence: int
    payload: bytes
    terminal: bool


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise WindowsSupervisorClientError("Supervisor response contains duplicate fields.")
        value[key] = item
    return value


class WindowsSupervisorExecutionClient:
    """Authenticated, reconnectable client for one execution-scoped pipe."""

    def __init__(
        self,
        *,
        endpoint_id: str,
        execution_id: str,
        capability: bytes,
        api_factory: Callable[[], Any] | None = None,
    ) -> None:
        if not isinstance(endpoint_id, str) or len(endpoint_id) != 32:
            raise ValueError("endpoint_id must be a lowercase UUID hex identifier.")
        try:
            if uuid.UUID(hex=endpoint_id).hex != endpoint_id:
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError("endpoint_id must be a lowercase UUID hex identifier.") from None
        if not isinstance(execution_id, str) or not execution_id:
            raise ValueError("execution_id is required.")
        if not isinstance(capability, bytes) or len(capability) != 32:
            raise ValueError("capability must contain exactly 32 bytes.")
        if api_factory is not None and not callable(api_factory):
            raise TypeError("api_factory must be callable.")
        self.endpoint_id = endpoint_id
        self.execution_id = execution_id
        self._capability = base64.urlsafe_b64encode(capability).rstrip(b"=").decode("ascii")
        self._api_factory = api_factory
        self._pipe_name = rf"\\.\pipe\frankenstein-supervisor-{endpoint_id}"

    def _request(
        self,
        operation: str,
        *,
        after_sequence: int | None = None,
        max_bytes: int | None = None,
    ) -> dict[str, Any]:
        request = SupervisorRequest(
            request_id=uuid.uuid4().hex,
            execution_id=self.execution_id,
            capability=self._capability,
            operation=operation,
            after_sequence=after_sequence,
            max_bytes=max_bytes,
        )
        api = self._api_factory() if self._api_factory is not None else None
        try:
            raw = WindowsSupervisorPipeClient(self._pipe_name, api=api).request(request)
            if not isinstance(raw, bytes) or not raw or len(raw) > 1_048_576:
                raise WindowsSupervisorClientError("Supervisor response is empty or oversized.")
            value = json.loads(
                raw.decode("utf-8", errors="strict"),
                object_pairs_hook=_unique_object,
                parse_constant=lambda _value: (_ for _ in ()).throw(
                    WindowsSupervisorClientError("Supervisor response contains a non-finite value.")
                ),
            )
            if not isinstance(value, dict):
                raise WindowsSupervisorClientError("Supervisor response must be a JSON object.")
            return value
        except WindowsSupervisorClientError:
            raise
        except Exception as exc:
            raise WindowsSupervisorClientError(
                f"Supervisor {operation} request failed: {type(exc).__name__}."
            ) from exc

    def status(self) -> SupervisorRemoteStatus:
        value = self._request("status")
        if set(value) != {"state", "exit_code", "capture_sequence", "cancel_requested"}:
            raise WindowsSupervisorClientError("Supervisor status fields are invalid.")
        state = value["state"]
        exit_code = value["exit_code"]
        sequence = value["capture_sequence"]
        cancelled = value["cancel_requested"]
        if state not in {"running", "output_draining", "terminal", "uncertain"}:
            raise WindowsSupervisorClientError("Supervisor returned an unknown execution state.")
        if exit_code is not None and type(exit_code) is not int:
            raise WindowsSupervisorClientError("Supervisor exit code is invalid.")
        if type(sequence) is not int or sequence < 0 or type(cancelled) is not bool:
            raise WindowsSupervisorClientError("Supervisor status values are invalid.")
        if state == "running" and exit_code is not None:
            raise WindowsSupervisorClientError("Running supervisor reported an exit code.")
        if state == "terminal" and exit_code is None:
            raise WindowsSupervisorClientError("Terminal supervisor omitted its exit code.")
        return SupervisorRemoteStatus(state, exit_code, sequence, cancelled)

    def read_output(
        self,
        after_sequence: int,
        *,
        max_bytes: int = MAX_OUTPUT_READ_BYTES,
    ) -> SupervisorOutputBatch:
        request_after = after_sequence
        if type(request_after) is not int or request_after < 0:
            raise ValueError("after_sequence must be a non-negative integer.")
        if type(max_bytes) is not int or not 1 <= max_bytes <= MAX_OUTPUT_READ_BYTES:
            raise ValueError("max_bytes is outside the permitted output-read bound.")
        value = self._request(
            "read_output", after_sequence=request_after, max_bytes=max_bytes,
        )
        if set(value) != {"after_sequence", "through_sequence", "payload_base64", "terminal"}:
            raise WindowsSupervisorClientError("Supervisor output fields are invalid.")
        returned_after = value["after_sequence"]
        through = value["through_sequence"]
        encoded = value["payload_base64"]
        terminal = value["terminal"]
        if (
            type(returned_after) is not int or returned_after != request_after
            or type(through) is not int or through < returned_after
            or not isinstance(encoded, str) or type(terminal) is not bool
        ):
            raise WindowsSupervisorClientError("Supervisor output metadata is invalid.")
        try:
            payload = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            raise WindowsSupervisorClientError("Supervisor output payload is invalid base64.") from None
        if len(payload) > max_bytes:
            raise WindowsSupervisorClientError("Supervisor output exceeded the requested byte limit.")
        if through == returned_after and payload:
            raise WindowsSupervisorClientError("Supervisor output advanced no sequence for non-empty data.")
        return SupervisorOutputBatch(returned_after, through, payload, terminal)

    def cancel(self) -> dict[str, Any]:
        value = self._request("cancel")
        if set(value) != {"cancel_requested", "state"}:
            raise WindowsSupervisorClientError("Supervisor cancellation response fields are invalid.")
        if type(value["cancel_requested"]) is not bool or value["state"] not in {"cancelling", "terminal"}:
            raise WindowsSupervisorClientError("Supervisor cancellation response is invalid.")
        return value

    def acknowledge_terminal(self) -> None:
        value = self._request("ack_terminal")
        if set(value) == {"acknowledged", "stage", "error_type", "error_code"}:
            if (
                value["acknowledged"] is False
                and value["stage"] in {
                    "terminal_check", "persistence_callback",
                    "persist_terminal_ack", "persistence_confirmation",
                }
                and isinstance(value["error_type"], str)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,79}", value["error_type"])
                and value["error_code"] in {
                    "terminal_not_ready", "callback_unavailable", "persistence_failed",
                    "task_attempt_missing", "attempt_not_current",
                    "task_attempt_not_terminal", "execution_id_mismatch",
                    "conflicting_ack", "capture_not_finalized",
                    "reconciliation_failed", "confirmation_missing",
                    "terminal_precondition_failed", "journal_discovery_failed",
                    "journal_directory_verify_failed", "journal_enumeration_failed",
                    "journal_record_verification_failed", "journal_terminal_append_failed",
                    "journal_digest_failed",
                    "postgres_reconciliation_failed",
                }
            ):
                raise WindowsSupervisorClientError(
                    "Supervisor rejected terminal ACK at "
                    f"{value['stage']} ({value['error_type']}/{value['error_code']})."
                )
            raise WindowsSupervisorClientError("Supervisor ACK error response is invalid.")
        if set(value) != {"acknowledged"} or value["acknowledged"] is not True:
            raise WindowsSupervisorClientError("Supervisor did not confirm terminal acknowledgement.")
