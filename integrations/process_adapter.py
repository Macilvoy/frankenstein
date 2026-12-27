"""Shared supervised subprocess transport for native-session harness adapters."""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .credential_runtime import build_subprocess_environment
from .identity import validate_execution_id

from .contracts import (
    AvailabilityStatus,
    CapabilityEvidence,
    ExecutionRecoveryCapability,
    EvidenceStatus,
    HarnessDescriptor,
    HarnessExecution,
    HarnessExecutionError,
    HarnessExecutionRequest,
    HarnessExecutionResult,
    HarnessInspection,
    HarnessUnavailableError,
)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(slots=True)
class _ProcessRecord:
    execution_id: str
    process: subprocess.Popen
    output_path: Path
    started_at: datetime
    cancelled: bool = False
    finished_at: datetime | None = None
    reader: threading.Thread | None = None
    prepared_credentials: object | None = None
    redactor: object | None = None
    capture_failed: bool = False
    native_session_id: str | None = None


class ProcessHarnessAdapter:
    """In-memory process supervision with bounded, file-backed output capture.

    This adapter intentionally does not claim restart recovery: a process handle
    cannot safely be reconstructed after the Python process exits.
    """

    identifier = ""
    display_name = ""
    supports_managed_credentials = False
    supports_output_redaction = False
    recovery_capabilities: frozenset[ExecutionRecoveryCapability] = frozenset()
    config_directory = ""

    def __init__(
        self,
        executable: str | None = None,
        *,
        data_dir: str | Path | None = None,
        max_output_chars: int = 1_000_000,
    ) -> None:
        if max_output_chars < 1024:
            raise ValueError("max_output_chars must be at least 1024")
        self.executable = executable or shutil.which(self.command_name)
        self.max_output_chars = max_output_chars
        if data_dir is None:
            base = os.environ.get("LOCALAPPDATA")
            if base:
                data_dir = Path(base) / "Frankenstein" / "harness-executions"
            else:
                data_dir = Path.home() / ".local" / "share" / "frankenstein" / "harness-executions"
        self.data_dir = Path(data_dir).expanduser()
        self._executions: dict[str, _ProcessRecord] = {}
        self._lock = threading.RLock()

    @property
    def command_name(self) -> str:
        raise NotImplementedError

    def _build_command(self, request: HarnessExecutionRequest) -> list[str]:
        raise NotImplementedError

    def _stdin_payload(self, request: HarnessExecutionRequest) -> bytes | None:
        """Return an optional private prompt payload delivered through stdin."""
        return None

    def _prepare_request(self, request: HarnessExecutionRequest) -> HarnessExecutionRequest:
        return request

    def _native_session_id_from_output(self, output: str) -> str | None:
        return None

    def _configuration_detected(self) -> bool:
        return (Path.home() / self.config_directory).is_dir()

    def inspect(self) -> HarnessInspection:
        version = None
        diagnostic = ""
        if self.executable:
            try:
                result = subprocess.run(
                    [self.executable, "--version"],
                    env=build_subprocess_environment(
                        None, harness_id=self.identifier
                    )[0],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=8,
                    check=False,
                    shell=False,
                )
                version = (result.stdout or "").strip()[:512] or None
                if result.returncode:
                    diagnostic = f"version command exited {result.returncode}"
            except (OSError, subprocess.TimeoutExpired) as exc:
                diagnostic = type(exc).__name__

        available = bool(self.executable and version and not diagnostic)
        status = (
            AvailabilityStatus.AVAILABLE
            if available else AvailabilityStatus.UNAVAILABLE
        )
        descriptor = HarnessDescriptor(
            identifier=self.identifier,
            display_name=self.display_name,
            version=version,
            executable=self.executable,
            installation_detected=bool(self.executable),
            configuration_detected=self._configuration_detected(),
            availability=status,
            capabilities=(
                CapabilityEvidence(
                    "non_interactive_execution",
                    EvidenceStatus.VERIFIED if available else EvidenceStatus.UNKNOWN,
                    source=f"{self.identifier}_one_shot_cli",
                ),
                CapabilityEvidence(
                    "process_polling",
                    EvidenceStatus.VERIFIED,
                    source="frankenstein_subprocess_supervisor",
                ),
                CapabilityEvidence(
                    "restart_recovery",
                    EvidenceStatus.UNKNOWN,
                    source="process_local_identity",
                    details="Not supported by this adapter; execution handles are in-memory.",
                ),
                CapabilityEvidence(
                    "automatic_tool_approval",
                    EvidenceStatus.UNKNOWN,
                    source="native_harness_policy",
                    details="No approval-bypass flags are supplied by this adapter.",
                ),
                CapabilityEvidence(
                    "request_context_delivery",
                    EvidenceStatus.VERIFIED,
                    source="frankenstein_native_request_renderer",
                    details="Request context is serialized into the native prompt as untrusted JSON reference data.",
                ),
                CapabilityEvidence(
                    "project_identity_delivery",
                    EvidenceStatus.VERIFIED,
                    source="frankenstein_native_request_renderer",
                    details="Project and verified checkout IDs are included; cwd is independently pinned.",
                ),
                CapabilityEvidence(
                    "approved_capability_requirement_delivery",
                    EvidenceStatus.VERIFIED,
                    source="frankenstein_native_request_renderer",
                    details="Approved capability requirements are included as requirements, not permission grants.",
                ),
                CapabilityEvidence(
                    "execution_constraint_delivery",
                    EvidenceStatus.VERIFIED,
                    source="frankenstein_native_request_renderer",
                ),
                CapabilityEvidence(
                    "native_tool_inventory",
                    EvidenceStatus.UNKNOWN,
                    source="native_harness",
                    details="Native tools remain harness-managed and are not exposed through a shared Frankenstein tool catalog.",
                ),
                CapabilityEvidence(
                    "native_artifact_collection",
                    EvidenceStatus.UNKNOWN,
                    source="native_harness",
                    details="No shared Frankenstein artifact collector is configured for this adapter.",
                ),
                CapabilityEvidence(
                    "native_system_prompt_parity",
                    EvidenceStatus.UNKNOWN,
                    source="native_harness_configuration",
                ),
                CapabilityEvidence(
                    "native_context_window_parity",
                    EvidenceStatus.UNKNOWN,
                    source="native_model_configuration",
                ),
                CapabilityEvidence(
                    "native_inference_settings_parity",
                    EvidenceStatus.UNKNOWN,
                    source="native_model_configuration",
                ),
                CapabilityEvidence(
                    "model_server_request_parity",
                    EvidenceStatus.UNKNOWN,
                    source="native_model_transport",
                ),
            ),
            diagnostic=diagnostic,
        )
        return HarnessInspection(descriptor=descriptor, availability=status)

    def _working_directory(self, request: HarnessExecutionRequest) -> Path:
        raw = request.metadata.get("cwd")
        cwd = Path(raw).expanduser().resolve() if raw else Path.cwd().resolve()
        if not cwd.is_dir():
            raise HarnessExecutionError("Harness working directory does not exist")
        return cwd

    def start(self, request: HarnessExecutionRequest) -> HarnessExecution:
        if not self.executable:
            raise HarnessUnavailableError(
                f"{self.display_name} executable was not found"
            )

        request = self._prepare_request(request).prepare_native_delivery(transport="stdin")
        cwd = self._working_directory(request)
        command = self._build_command(request)
        stdin_payload = self._stdin_payload(request)
        if stdin_payload is not None and not isinstance(stdin_payload, bytes):
            raise HarnessExecutionError("Native stdin payload must be bytes.")
        delivery = request.prepared_credentials
        if delivery is not None:
            delivery.close()
            raise HarnessExecutionError(
                "This harness has no verified model-isolated credential delivery channel."
            )
        execution_id = validate_execution_id(
            request.execution_id or str(uuid.uuid4())
        )
        if delivery is not None and delivery.execution_id != execution_id:
            raise HarnessExecutionError("Prepared credentials do not match execution identity.")
        if delivery is not None and delivery.harness_id != self.identifier:
            raise HarnessExecutionError("Prepared credentials do not match harness identity.")
        environment, redactor = build_subprocess_environment(
            delivery, harness_id=self.identifier
        )
        directory = self.data_dir / execution_id
        try:
            directory.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            environment.clear()
            if redactor is not None:
                redactor.abort()
            if delivery is not None:
                delivery.close()
            raise HarnessExecutionError(
                "Could not create harness execution directory"
            ) from exc

        output_path = directory / "output.log"
        started_at = _utc_now()
        process_options: dict[str, object] = {}
        if os.name == "nt":
            process_options["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        else:
            process_options["start_new_session"] = True

        stdin_stream = None
        try:
            if stdin_payload is not None:
                # A temporary file avoids Windows command-line length limits and
                # pipe-write deadlocks while keeping prompt bytes off disk after
                # the child has inherited its standard-input handle.
                stdin_stream = tempfile.TemporaryFile(mode="w+b")
                stdin_stream.write(stdin_payload)
                stdin_stream.flush()
                stdin_stream.seek(0)
            process = subprocess.Popen(
                command,
                cwd=str(cwd),
                env=environment,
                stdin=stdin_stream if stdin_stream is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                shell=False,
                close_fds=True,
                **process_options,
            )
            environment.clear()
        except (OSError, ValueError) as exc:
            environment.clear()
            if redactor is not None:
                redactor.abort()
            if delivery is not None:
                delivery.close()
            raise HarnessExecutionError(
                f"Could not start {self.display_name} process: {type(exc).__name__}"
            ) from exc
        finally:
            if stdin_stream is not None:
                stdin_stream.close()

        record = _ProcessRecord(
            execution_id=execution_id,
            process=process,
            output_path=output_path,
            started_at=started_at,
            prepared_credentials=delivery,
            redactor=redactor,
            native_session_id=request.metadata.get("native_session_id"),
        )
        record.reader = threading.Thread(
            target=self._capture_output,
            args=(record,),
            name=f"frankenstein-{self.identifier}-capture",
            daemon=True,
        )
        record.reader.start()
        with self._lock:
            self._executions[execution_id] = record

        return HarnessExecution(
            execution_id=execution_id,
            harness_id=self.identifier,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
            started_at=started_at,
            native_session_id=record.native_session_id,
            metadata={
                "process_id": str(process.pid),
                "dispatch_mode": f"{self.identifier}_one_shot",
                "output_path": str(output_path),
                **request.delivery_metadata(),
            },
        )

    def _capture_output(self, record: _ProcessRecord) -> None:
        """Persist only redacted process output; discard capture on any failure."""
        assert record.process.stdout is not None
        try:
            with record.output_path.open("wb") as output_stream:
                while True:
                    chunk = record.process.stdout.read1(8192)
                    if not chunk:
                        break
                    if record.redactor is None:
                        safe = chunk
                    else:
                        safe = record.redactor.feed_bytes(chunk).encode("utf-8")
                    if safe:
                        output_stream.write(safe)
                        # Running executions must expose complete redacted chunks
                        # to get_result without waiting for process termination.
                        output_stream.flush()
                if record.redactor is not None:
                    tail = record.redactor.flush().encode("utf-8")
                    if tail:
                        output_stream.write(tail)
                output_stream.flush()
                os.fsync(output_stream.fileno())
        except Exception:
            record.capture_failed = True
            if record.redactor is not None:
                record.redactor.abort()
            try:
                record.output_path.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            try:
                record.process.stdout.close()
            except OSError:
                pass
            if record.process.poll() is None:
                # EOF means every writer has closed stdout, but the process can
                # still be completing shutdown. Do not mistake that short window
                # for a capture failure or kill a process that exited cleanly.
                try:
                    record.process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    record.capture_failed = True
                    try:
                        self._terminate(record.process)
                    except Exception:
                        pass
            if record.prepared_credentials is not None:
                record.prepared_credentials.close()

    def _read_output(self, path: Path) -> str:
        try:
            with path.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                size = stream.tell()
                start = max(0, size - self.max_output_chars * 4)
                stream.seek(start)
                raw = stream.read()
            value = raw.decode("utf-8", errors="replace")
            if len(value) > self.max_output_chars:
                value = value[-self.max_output_chars:]
            if start:
                value = "[Earlier output truncated]\n" + value
            return value
        except OSError:
            return ""

    def get_result(self, execution_id: str) -> HarnessExecutionResult:
        with self._lock:
            record = self._executions.get(execution_id)
        if record is None:
            raise HarnessExecutionError(
                "Unknown execution ID; this adapter does not support restart recovery"
            )

        return_code = record.process.poll()
        if return_code is not None and record.reader is not None:
            record.reader.join(timeout=10)
            if record.reader.is_alive():
                record.capture_failed = True
                if record.redactor is not None:
                    record.redactor.abort()
                if record.prepared_credentials is not None:
                    record.prepared_credentials.close()
                try:
                    record.output_path.unlink(missing_ok=True)
                except OSError:
                    pass
        if record.capture_failed:
            if return_code is None:
                self._terminate(record.process)
                return_code = record.process.poll()
                if record.reader is not None:
                    record.reader.join(timeout=10)
            if record.redactor is not None:
                record.redactor.abort()
            if record.prepared_credentials is not None:
                record.prepared_credentials.close()
            try:
                record.output_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise HarnessExecutionError("Output capture failed; persisted output was discarded.")
        if return_code is not None and record.prepared_credentials is not None:
            record.prepared_credentials.close()
        output = self._read_output(record.output_path)
        if return_code is not None and record.native_session_id is None:
            record.native_session_id = self._native_session_id_from_output(output)
        if return_code is None:
            return HarnessExecutionResult(
                execution_id=execution_id,
                status="running",
                output=output,
                metadata={
                    "process_id": str(record.process.pid),
                    **({"native_session_id": record.native_session_id} if record.native_session_id else {}),
                },
            )

        if record.finished_at is None:
            record.finished_at = _utc_now()
        if record.cancelled:
            status = "cancelled"
            category = "cancelled"
            diagnostic = "Harness process was cancelled."
        elif return_code == 0:
            status = "succeeded"
            category = None
            diagnostic = ""
        else:
            status = "failed"
            category = "process-exit"
            diagnostic = f"{self.display_name} exited with code {return_code}"

        return HarnessExecutionResult(
            execution_id=execution_id,
            status=status,
            output=output,
            error_category=category,
            diagnostic=diagnostic,
            finished_at=record.finished_at,
            metadata={
                "process_id": str(record.process.pid),
                "exit_code": str(return_code),
                **({"native_session_id": record.native_session_id} if record.native_session_id else {}),
            },
        )

    def _terminate(self, process: subprocess.Popen) -> None:
        if process.poll() is not None:
            return
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    env=build_subprocess_environment(
                        None, harness_id=self.identifier
                    )[0],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                    check=False,
                    shell=False,
                )
            except (OSError, subprocess.TimeoutExpired):
                pass
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def cancel(self, execution_id: str) -> None:
        with self._lock:
            record = self._executions.get(execution_id)
        if record is None:
            raise HarnessExecutionError("Unknown harness execution ID")
        record.cancelled = True
        self._terminate(record.process)
        if record.reader is not None:
            record.reader.join(timeout=10)
            if record.reader.is_alive():
                record.capture_failed = True
                if record.redactor is not None:
                    record.redactor.abort()
                if record.prepared_credentials is not None:
                    record.prepared_credentials.close()
                try:
                    record.output_path.unlink(missing_ok=True)
                except OSError:
                    pass
        if record.prepared_credentials is not None:
            record.prepared_credentials.close()
        record.finished_at = _utc_now()
