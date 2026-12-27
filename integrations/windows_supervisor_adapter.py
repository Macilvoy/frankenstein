"""Harness-facing bridge for executions owned by a detached supervisor.

A deployment launcher supplies an already authenticated client after completing
the inherited-pipe readiness handshake. The one-time capability is transferred
only in that nonce-bound private response; its durable recovery copy remains in
the trusted DPAPI store. This module never accepts capability material from
task metadata or a durable manifest.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

from integrations.contracts import (
    HarnessExecution,
    HarnessExecutionError,
    HarnessExecutionRequest,
    HarnessExecutionResult,
    ExecutionRecoveryCapability,
)
from integrations.windows_supervisor_client import WindowsSupervisorExecutionClient
from integrations.windows_supervisor_bootstrap import SupervisorBootstrapReady
from integrations.windows_supervisor_output_handoff import (
    WindowsSupervisorOutputHandoff,
    WindowsSupervisorOutputHandoffError,
)


class DetachedSupervisorAdapterError(HarnessExecutionError):
    """The detached supervisor adapter bridge could not complete safely."""


@dataclass(frozen=True, slots=True)
class DetachedSupervisorLaunch:
    """Trusted launch result; client is built only after capability retrieval."""

    client: WindowsSupervisorExecutionClient
    endpoint_id: str
    execution_id: str
    supervisor_pid: int
    native_launch: Any | None = None
    root_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.client, WindowsSupervisorExecutionClient):
            raise TypeError("client must be an authenticated supervisor client")
        if self.client.execution_id != self.execution_id:
            raise ValueError("launch and client execution identities differ")
        if len(self.endpoint_id) != 32 or type(self.supervisor_pid) is not int or self.supervisor_pid <= 0:
            raise ValueError("launch endpoint or supervisor process identity is invalid")
        if self.native_launch is not None and not callable(getattr(self.native_launch, "close", None)):
            raise TypeError("native_launch must provide close()")
        if self.root_id is not None and (not isinstance(self.root_id, str) or not self.root_id.strip()):
            raise ValueError("root_id must be a non-empty string when supplied")

    @classmethod
    def from_verified_ready(
        cls, process_launch: Any, ready: SupervisorBootstrapReady, *, api_factory: Any | None = None,
    ) -> "DetachedSupervisorLaunch":
        """Consume the launcher's one-time capability transfer into an IPC client."""
        if not isinstance(ready, SupervisorBootstrapReady):
            raise TypeError("ready must be a nonce-verified SupervisorBootstrapReady")
        if getattr(process_launch, "pid", None) != ready.supervisor_pid:
            raise DetachedSupervisorAdapterError("Readiness PID does not match the native process handle.")
        client = process_launch.create_client(api_factory=api_factory)
        return cls(
            client=client, endpoint_id=ready.endpoint_id,
            execution_id=ready.execution_id, supervisor_pid=ready.supervisor_pid,
            native_launch=process_launch,
            # Root identity comes from the trusted installer-created launch
            # object, never from task metadata or the child readiness message.
            root_id=getattr(process_launch, "root_id", None),
        )

    def close(self) -> None:
        if self.native_launch is not None:
            self.native_launch.close()


def _abort_detached_launch(launch: DetachedSupervisorLaunch | None) -> None:
    """Terminate an uncommitted detached launch and release its native handle."""
    if launch is None or launch.native_launch is None:
        return
    terminate = getattr(launch.native_launch, "terminate", None)
    if callable(terminate):
        try:
            terminate()
        except Exception:
            pass
    try:
        launch.close()
    except Exception:
        pass


def complete_detached_supervisor_launch(
    process_launch: Any, *, timeout_seconds: float = 30.0, api_factory: Any | None = None,
) -> DetachedSupervisorLaunch:
    """Send one request, await nonce/PID-verified readiness, and consume its capability."""
    if not callable(getattr(process_launch, "send_request", None)):
        raise TypeError("process_launch must provide send_request()")
    if not callable(getattr(process_launch, "receive_ready", None)):
        raise TypeError("process_launch must provide receive_ready()")
    if not callable(getattr(process_launch, "close", None)):
        raise TypeError("process_launch must provide close()")
    try:
        process_launch.send_request()
        ready = process_launch.receive_ready(timeout_seconds=timeout_seconds)
        return DetachedSupervisorLaunch.from_verified_ready(
            process_launch, ready, api_factory=api_factory,
        )
    except BaseException:
        terminate = getattr(process_launch, "terminate", None)
        if callable(terminate):
            try:
                terminate()
            except Exception:
                pass
        try:
            process_launch.close()
        except Exception:
            pass
        raise


@dataclass(slots=True)
class _DetachedRecord:
    request: HarnessExecutionRequest
    launch: DetachedSupervisorLaunch
    handoff: WindowsSupervisorOutputHandoff
    output: bytearray
    cancelled: bool = False
    terminal_result: HarnessExecutionResult | None = None


class DetachedSupervisorAdapterBridge:
    """Map HarnessAdapter start/poll/cancel onto a trusted launch provider.

    The persistence callback must commit bytes and sequence atomically in the
    caller's durable store and return exactly True. Live-process reattachment
    and terminal-state reconciliation are advertised only when an explicit
    reconnect provider is configured; that provider must authenticate and
    restore the existing execution rather than launch a replacement.
    """

    @property
    def requires_completion_acknowledgement(self) -> bool:
        return True

    @property
    def supports_adapter_restoration(self) -> bool:
        """Whether this provider can authenticate and restore an existing execution."""
        return self._reconnect_provider is not None

    @property
    def recovery_capabilities(self):
        if not self.supports_adapter_restoration:
            return frozenset()
        return frozenset({
            ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT,
            ExecutionRecoveryCapability.TERMINAL_STATE_RECONCILIATION,
        })

    def __init__(
        self,
        *,
        harness_id: str,
        launch: Callable[[HarnessExecutionRequest, tuple[str, ...], str], DetachedSupervisorLaunch],
        command_builder: Callable[[HarnessExecutionRequest], tuple[str, ...]],
        persistence_factory: Callable[[str], Callable[[bytes, int], bool]],
        reconnect_provider: Any | None = None,
    ) -> None:
        if not harness_id or not callable(launch) or not callable(command_builder) or not callable(persistence_factory):
            raise TypeError("harness_id and all bridge providers are required")
        self.identifier = harness_id
        self._launch = launch
        self._command_builder = command_builder
        if reconnect_provider is not None and not callable(getattr(reconnect_provider, "reconnect", None)):
            raise TypeError("reconnect_provider must provide reconnect()")
        self._reconnect_provider = reconnect_provider
        self._persistence_factory = persistence_factory
        self._records: dict[str, _DetachedRecord] = {}

    def start(self, request: HarnessExecutionRequest) -> HarnessExecution:
        if request.prepared_credentials is not None:
            request.prepared_credentials.close()
            raise DetachedSupervisorAdapterError(
                "Detached launch requires an explicit deployment credential/redaction provider."
            )
        command = self._command_builder(request)
        if not isinstance(command, tuple) or not command or any(not isinstance(arg, str) or not arg for arg in command):
            raise DetachedSupervisorAdapterError("Harness command builder returned an invalid command.")
        if os.name == "nt":
            command_line = subprocess.list2cmdline(command)
            command_units = len(command_line.encode("utf-16-le")) // 2
            if command_units > 30000:
                raise DetachedSupervisorAdapterError(
                    "Detached native prompt exceeds the safe Windows command-line budget; "
                    "use the ordinary stdin-backed adapter path or reduce supplied context."
                )
        cwd = request.metadata.get("cwd")
        if not cwd:
            raise DetachedSupervisorAdapterError("Harness working directory is required.")
        launch: DetachedSupervisorLaunch | None = None
        try:
            launch = self._launch(request, command, cwd)
            if not isinstance(launch, DetachedSupervisorLaunch):
                raise TypeError("launch provider returned an invalid detached launch")
            if self._reconnect_provider is not None and not launch.root_id:
                raise DetachedSupervisorAdapterError(
                    "Restart recovery requires a trusted supervision-root identity."
                )
            persistence = self._persistence_factory(launch.execution_id)
            return self._register_record(request, launch, persistence)
        except DetachedSupervisorAdapterError:
            _abort_detached_launch(launch)
            raise
        except Exception as exc:
            _abort_detached_launch(launch)
            raise DetachedSupervisorAdapterError(
                f"Detached {self.identifier} launch failed: {type(exc).__name__}"
            ) from exc

    def _register_record(
        self,
        request: HarnessExecutionRequest,
        launch: DetachedSupervisorLaunch,
        persistence: Any,
    ) -> HarnessExecution:
        if not callable(persistence):
            raise TypeError("persistence factory must return a callable")
        # Durable stores may expose their committed cursor and bytes. Restore
        # both before reading the remote stream so a replacement worker neither
        # skips output nor returns an incomplete result.
        next_sequence = getattr(persistence, "next_sequence", 0)
        if callable(next_sequence):
            next_sequence = next_sequence()
        if type(next_sequence) is not int or next_sequence < 0:
            raise TypeError("durable output store returned an invalid cursor")
        output_bytes = getattr(persistence, "output_bytes", None)
        output = bytearray(output_bytes() if callable(output_bytes) else b"")
        if len(output) > 64 * 1024 * 1024:
            raise DetachedSupervisorAdapterError("Recovered output exceeds the adapter bound.")

        def persist(payload: bytes, sequence: int) -> bool:
            accepted = persistence(payload, sequence)
            if accepted is True:
                output.extend(payload)
                return True
            return False

        handoff = WindowsSupervisorOutputHandoff(
            launch.client, persist_batch=persist, after_sequence=next_sequence,
        )
        self._records[launch.execution_id] = _DetachedRecord(
            request, launch, handoff, output,
        )
        return HarnessExecution(
            execution_id=launch.execution_id,
            harness_id=self.identifier,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
            native_session_id=request.metadata.get("native_session_id"),
            metadata={
                "dispatch_mode": "detached_windows_supervisor",
                "supervisor_pid": str(launch.supervisor_pid),
                "endpoint_id": launch.endpoint_id,
                "root_id": launch.root_id,
                "native_session_id_required": (
                    "true" if request.metadata.get("native_session_id_required") is True else "false"
                ),
                "capture_sequence": str(next_sequence),
            },
        )

    def restore_existing(self, request: HarnessExecutionRequest) -> HarnessExecution:
        """Authenticate and restore an existing supervisor; never launch a process."""
        if self._reconnect_provider is None:
            raise DetachedSupervisorAdapterError("Live supervisor reconnect is not configured.")
        if request.prepared_credentials is not None:
            request.prepared_credentials.close()
            raise DetachedSupervisorAdapterError("Restart recovery cannot reuse ephemeral prepared credentials.")
        try:
            reconnected = self._reconnect_provider.reconnect(
                task_id=request.task_id, attempt_id=request.attempt_id,
            )
            return self.restore(request, reconnected)
        except Exception as exc:
            raise DetachedSupervisorAdapterError(
                f"Existing {self.identifier} supervisor could not be restored: {type(exc).__name__}"
            ) from exc

    def restore(
        self,
        request: HarnessExecutionRequest,
        reconnected: Any,
    ) -> HarnessExecution:
        """Rebuild an in-memory adapter record around an authenticated live client."""
        identity = getattr(reconnected, "identity", None)
        client = getattr(reconnected, "client", None)
        if (
            identity is None or client is None
            or identity.task_id != request.task_id
            or identity.attempt_id != request.attempt_id
            or identity.harness_id != self.identifier
        ):
            raise DetachedSupervisorAdapterError(
                "Reconnected supervisor does not match the requested task attempt."
            )
        launch = DetachedSupervisorLaunch(
            client=client,
            endpoint_id=identity.endpoint_id,
            execution_id=identity.execution_id,
            supervisor_pid=identity.supervisor_pid,
            root_id=identity.root_id,
        )
        persistence = self._persistence_factory(identity.execution_id)
        if (
            not hasattr(persistence, "next_sequence")
            or not callable(getattr(persistence, "output_bytes", None))
        ):
            raise DetachedSupervisorAdapterError(
                "Live restoration requires a durable output store with a committed cursor and byte reader."
            )
        try:
            return self._register_record(request, launch, persistence)
        except Exception:
            self._records.pop(identity.execution_id, None)
            raise

    def get_result(self, execution_id: str) -> HarnessExecutionResult:
        record = self._records.get(execution_id)
        if record is None:
            raise DetachedSupervisorAdapterError(
                "Unknown detached execution; restart recovery is not enabled."
            )
        if record.terminal_result is not None:
            return record.terminal_result
        try:
            drained = record.handoff.drain_once(acknowledge_terminal=False)
            status = record.launch.client.status()
        except Exception as exc:
            raise DetachedSupervisorAdapterError(
                f"Detached supervisor polling failed: {type(exc).__name__}"
            ) from exc
        output = bytes(record.output).decode("utf-8", errors="replace")
        session_metadata = (
            {"native_session_id": record.request.metadata["native_session_id"]}
            if record.request.metadata.get("native_session_id") else {}
        )
        if status.state != "terminal" or not drained.output_terminal:
            return HarnessExecutionResult(
                execution_id=execution_id, status="running", output=output,
                metadata={
                    "capture_sequence": str(record.handoff.next_sequence),
                    **session_metadata,
                },
            )
        if status.exit_code == 0 and not record.cancelled:
            state, category, diagnostic = "succeeded", None, ""
        elif record.cancelled:
            state, category, diagnostic = "cancelled", "cancelled", "Harness execution was cancelled."
        else:
            state, category, diagnostic = "failed", "process-exit", f"Harness exited with code {status.exit_code}"
        terminal_result = HarnessExecutionResult(
            execution_id=execution_id, status=state, output=output,
            error_category=category, diagnostic=diagnostic,
            finished_at=datetime.now(timezone.utc),
            metadata={
                "exit_code": str(status.exit_code),
                "capture_sequence": str(record.handoff.next_sequence),
                **session_metadata,
            },
        )
        # The execution coordinator persists the terminal attempt and result;
        # the worker then finalizes the task and lease. Only that worker-owned
        # path may acknowledge this supervisor.
        record.terminal_result = terminal_result
        return record.terminal_result

    def persisted_execution_metadata(self, execution: HarnessExecution) -> dict[str, str]:
        """Translate this provider's identity into its own durable metadata schema."""
        values = dict(getattr(execution, "metadata", {}) or {})
        result = {
            "native_dispatch_mode": "detached_windows_supervisor",
        }
        for source, target in (
            ("root_id", "native_root_id"),
            ("endpoint_id", "native_endpoint_id"),
            ("supervisor_pid", "native_process_id"),
            ("native_session_id_required", "native_session_id_required"),
        ):
            value = values.get(source)
            if isinstance(value, str) and value.strip():
                result[target] = value.strip()
        native_session_id = getattr(execution, "native_session_id", None)
        if isinstance(native_session_id, str) and native_session_id.strip():
            result["native_session_id"] = native_session_id.strip()
        return result

    def acknowledge_terminal(self, execution_id: str) -> None:
        record = self._records.get(execution_id)
        if record is None or record.terminal_result is None:
            raise DetachedSupervisorAdapterError(
                "Cannot acknowledge a supervisor before terminal result persistence."
            )
        try:
            record.handoff.acknowledge_terminal()
        except Exception as exc:
            detail = " ".join(str(exc).split())[:400]
            raise DetachedSupervisorAdapterError(
                "Worker task finalization succeeded but supervisor acknowledgement failed "
                f"({type(exc).__name__}): {detail}"
            ) from exc
        record.launch.close()

    def cancel(self, execution_id: str) -> None:
        record = self._records.get(execution_id)
        if record is None:
            raise DetachedSupervisorAdapterError("Unknown detached execution ID.")
        try:
            response = record.launch.client.cancel()
            if response["cancel_requested"]:
                record.cancelled = True
        except Exception as exc:
            raise DetachedSupervisorAdapterError(
                f"Detached supervisor cancellation failed: {type(exc).__name__}"
            ) from exc
