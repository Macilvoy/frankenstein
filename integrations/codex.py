"""Supervised Codex CLI adapter."""
from __future__ import annotations

import json
import ctypes
import hashlib
import mimetypes
import os
import shutil
import stat
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .credential_runtime import build_subprocess_environment
from .identity import validate_execution_id
from .artifacts import (
    MAX_ARTIFACT_BYTES,
    MAX_ARTIFACTS_PER_EXECUTION,
    MAX_ARTIFACT_TOTAL_BYTES,
    HarnessArtifact,
    validate_artifact_content,
)
from .contracts import (
    ExecutionRecoveryCapability,
    AvailabilityStatus,
    CapabilityEvidence,
    EvidenceStatus,
    HarnessDescriptor,
    HarnessExecution,
    HarnessExecutionError,
    HarnessExecutionRequest,
    HarnessExecutionResult,
    HarnessInspection,
    HarnessUnavailableError,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _execution_data_root() -> Path:
    override = os.environ.get("FRANKENSTEIN_EXECUTION_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()

    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA")
        if base:
            return Path(base) / "Frankenstein" / "data" / "executions" / "codex"

    xdg = os.environ.get("XDG_DATA_HOME")
    if xdg:
        return Path(xdg) / "frankenstein" / "executions" / "codex"

    if __import__("sys").platform == "darwin":
        return (
            Path.home() / "Library" / "Application Support"
            / "Frankenstein" / "executions" / "codex"
        )

    if os.name == "nt":
        return (
            Path.home() / "AppData" / "Local"
            / "Frankenstein" / "data" / "executions" / "codex"
        )

    return (
        Path.home() / ".local" / "share"
        / "frankenstein" / "executions" / "codex"
    )


def _atomic_json_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    encoded = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, indent=2
    )
    temporary.write_text(encoded + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _persist_manifest(record: _Execution) -> None:
    payload = dict(record.manifest)
    payload.update({
        "execution_id": record.execution_id,
        "process_id": record.process.pid,
        "process_identity": record.manifest.get("process_identity"),
        "native_session_id": record.session_id,
        "event_log_path": str(record.event_log_path),
        "output_path": str(record.output_path),
        "manifest_path": str(record.manifest_path),
        "started_at": record.started_at.isoformat(),
    })
    _atomic_json_write(record.manifest_path, payload)
    record.manifest = payload



@dataclass
class _Execution:
    execution_id: str
    process: subprocess.Popen[str]
    directory: str
    output_path: Path
    event_log_path: Path
    manifest_path: Path
    started_at: datetime
    event_offset: int = 0
    manifest: dict[str, Any] = field(default_factory=dict)
    reader: threading.Thread | None = None
    session_id: str | None = None
    output: str = ""
    diagnostic: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    turn_completed: bool = False
    turn_failed: bool = False
    finished_at: datetime | None = None
    cancelled: bool = False
    return_code: int | None = None
    lock: threading.RLock = field(default_factory=threading.RLock)
    prepared_credentials: Any = None
    redactor: Any = None
    capture_failed: bool = False




def _windows_process_identity(pid: int) -> str:
    """Return the Windows process creation FILETIME as a stable identity."""
    if os.name != "nt":
        raise HarnessExecutionError(
            "Automatic process reattachment is currently supported on Windows only."
        )

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", ctypes.c_uint32),
            ("dwHighDateTime", ctypes.c_uint32),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = ctypes.c_void_p
    kernel.OpenProcess.argtypes = [
        ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32
    ]
    kernel.GetProcessTimes.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]

    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        raise HarnessExecutionError(
            "Cannot verify native process identity."
        )

    try:
        created = FILETIME()
        exited = FILETIME()
        kernel_time = FILETIME()
        user_time = FILETIME()
        ok = kernel.GetProcessTimes(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel_time),
            ctypes.byref(user_time),
        )
        if not ok:
            raise HarnessExecutionError(
                "Cannot read native process creation identity."
            )
        value = (
            (int(created.dwHighDateTime) << 32)
            | int(created.dwLowDateTime)
        )
        return str(value)
    finally:
        kernel.CloseHandle(handle)


class _AttachedWindowsProcess:
    """Minimal process interface for a verified, reattached Windows process."""

    def __init__(self, pid: int, expected_identity: str):
        if os.name != "nt":
            raise HarnessExecutionError(
                "Native process reattachment is unsupported on this platform."
            )

        self.pid = int(pid)
        self.returncode = None
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.OpenProcess.restype = ctypes.c_void_p
        self._kernel.OpenProcess.argtypes = [
            ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32
        ]
        self._kernel.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)
        ]
        self._kernel.WaitForSingleObject.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32
        ]
        self._kernel.TerminateProcess.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32
        ]
        self._kernel.CloseHandle.argtypes = [ctypes.c_void_p]

        # Query, synchronize and terminate rights. No broad process access.
        self._handle = self._kernel.OpenProcess(
            0x1000 | 0x00100000 | 0x0001,
            False,
            self.pid,
        )
        if not self._handle:
            raise HarnessExecutionError(
                "Native process no longer exists or cannot be opened; "
                "execution outcome is ambiguous."
            )

        try:
            actual_identity = _windows_process_identity(self.pid)
            if actual_identity != expected_identity:
                raise HarnessExecutionError(
                    "PID identity mismatch; refusing to attach to a reused PID."
                )
        except BaseException:
            self._kernel.CloseHandle(self._handle)
            self._handle = None
            raise

    def poll(self):
        if self._handle is None:
            return self.returncode

        code = ctypes.c_uint32()
        if not self._kernel.GetExitCodeProcess(
            self._handle, ctypes.byref(code)
        ):
            raise HarnessExecutionError(
                "Could not inspect reattached process state."
            )

        if code.value == 259:  # STILL_ACTIVE
            return None

        self.returncode = int(code.value)
        return self.returncode

    def wait(self, timeout=None):
        if self._handle is None:
            return self.returncode

        milliseconds = (
            0xFFFFFFFF if timeout is None
            else max(0, min(int(timeout * 1000), 0xFFFFFFFE))
        )
        result = self._kernel.WaitForSingleObject(
            self._handle, milliseconds
        )
        if result == 0x00000102:  # WAIT_TIMEOUT
            raise __import__("subprocess").TimeoutExpired(
                "reattached-codex", timeout
            )
        if result != 0:
            raise HarnessExecutionError(
                "Waiting for reattached process failed."
            )
        return self.poll()

    def terminate(self):
        if self.poll() is None:
            if not self._kernel.TerminateProcess(self._handle, 1):
                raise HarnessExecutionError(
                    "Could not terminate verified Codex process."
                )

    def kill(self):
        self.terminate()


class CodexAdapter:
    """Runs native Codex CLI sessions as supervised subprocesses.

    Metadata accepted on HarnessExecutionRequest:
      cwd: existing working directory
      sandbox: read-only (default), workspace-write, or danger-full-access
      model: optional Codex model override
      profile: optional Codex configuration profile
      start_timeout_seconds: thread-start confirmation timeout

    No approval policy or sandbox bypass is silently enabled.
    """

    identifier = "codex"
    supports_managed_credentials = False
    supports_output_redaction = True

    @property
    def recovery_capabilities(self) -> frozenset[ExecutionRecoveryCapability]:
        capabilities = {
            ExecutionRecoveryCapability.TERMINAL_STATE_RECONCILIATION,
        }
        # Native process identity verification currently uses Windows APIs.
        if os.name == "nt":
            capabilities.add(
                ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT
            )
        return frozenset(capabilities)

    def __init__(
        self,
        executable: str | None = None,
        *,
        start_timeout_seconds: float = 45.0,
        max_event_chars: int = 65536,
    ) -> None:
        self.executable = executable or shutil.which("codex")
        self.start_timeout_seconds = start_timeout_seconds
        self.max_event_chars = max_event_chars
        self._executions: dict[str, _Execution] = {}
        self._lock = threading.RLock()

        if start_timeout_seconds <= 0:
            raise ValueError("start_timeout_seconds must be positive")
        if max_event_chars < 1024:
            raise ValueError("max_event_chars must be at least 1024")

    def _artifact_directory(self, execution_id: str, *, create: bool = False) -> Path:
        canonical_id = validate_execution_id(execution_id)
        root = _execution_data_root().resolve()
        execution_directory = root / canonical_id
        if (
            execution_directory.is_symlink()
            or execution_directory.is_junction()
            or not execution_directory.is_dir()
        ):
            raise HarnessExecutionError("Execution artifact source is unavailable.")
        resolved_execution = execution_directory.resolve(strict=True)
        if resolved_execution.parent != root:
            raise HarnessExecutionError("Execution artifact source escaped its managed root.")
        artifact_directory = execution_directory / "artifacts"
        if create:
            artifact_directory.mkdir(mode=0o700, exist_ok=True)
        if (
            artifact_directory.is_symlink()
            or artifact_directory.is_junction()
            or not artifact_directory.is_dir()
        ):
            raise HarnessExecutionError("Execution artifact directory is unavailable.")
        resolved_artifacts = artifact_directory.resolve(strict=True)
        if resolved_artifacts.parent != resolved_execution:
            raise HarnessExecutionError("Artifact directory escaped its execution root.")
        return resolved_artifacts

    @staticmethod
    def _read_verified_artifact_file(path: Path, *, max_bytes: int) -> bytes:
        try:
            before = path.lstat()
            if not stat.S_ISREG(before.st_mode) or path.is_symlink():
                raise HarnessExecutionError("Artifact is not a regular file.")
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
            flags |= getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(path, flags)
            try:
                opened = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(opened.st_mode)
                    or opened.st_nlink != 1
                    or (before.st_dev, before.st_ino) != (opened.st_dev, opened.st_ino)
                    or opened.st_size > max_bytes
                ):
                    raise HarnessExecutionError("Artifact changed or exceeded its size limit.")
                chunks = []
                remaining = max_bytes + 1
                while remaining:
                    chunk = os.read(descriptor, min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                content = b"".join(chunks)
                if len(content) > max_bytes or len(content) != opened.st_size:
                    raise HarnessExecutionError("Artifact changed or exceeded its size limit.")
                return content
            finally:
                os.close(descriptor)
        except HarnessExecutionError:
            raise
        except OSError:
            raise HarnessExecutionError("Artifact could not be read safely.") from None

    def list_artifacts(self, execution_id: str) -> tuple[HarnessArtifact, ...]:
        """List only direct, regular files in this execution's dedicated artifact directory."""
        try:
            canonical_id = validate_execution_id(execution_id)
            directory = self._artifact_directory(canonical_id)
            execution_directory = directory.parent
            manifest_path = execution_directory / "manifest.json"
            if (
                manifest_path.is_symlink()
                or manifest_path.is_junction()
                or not manifest_path.is_file()
            ):
                raise HarnessExecutionError("Execution manifest is unavailable.")
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if (
                not isinstance(manifest, dict)
                or manifest.get("schema_version") != 1
                or manifest.get("execution_id") != canonical_id
                or manifest.get("harness_id") != self.identifier
                or manifest.get("state") not in {"succeeded", "failed", "cancelled", "interrupted"}
            ):
                raise HarnessExecutionError("Execution is not in a verified terminal state.")
            entries = sorted(directory.iterdir(), key=lambda item: item.name.casefold())
            if len(entries) > MAX_ARTIFACTS_PER_EXECUTION:
                raise HarnessExecutionError("Artifact count exceeds the execution limit.")
            artifacts = []
            total = 0
            for path in entries:
                if path.is_symlink() or path.is_junction():
                    raise HarnessExecutionError("Artifact directory contains a symbolic link.")
                if not path.is_file():
                    raise HarnessExecutionError("Artifact directory contains a non-file entry.")
                resolved = path.resolve(strict=True)
                if resolved.parent != directory:
                    raise HarnessExecutionError("Artifact path escaped its managed directory.")
                content = self._read_verified_artifact_file(
                    resolved, max_bytes=MAX_ARTIFACT_BYTES
                )
                total += len(content)
                if total > MAX_ARTIFACT_TOTAL_BYTES:
                    raise HarnessExecutionError("Artifact total size exceeds the execution limit.")
                media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                artifacts.append(HarnessArtifact.identify(
                    path.name, media_type, len(content), hashlib.sha256(content).hexdigest()
                ))
            return tuple(artifacts)
        except HarnessExecutionError:
            raise
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            raise HarnessExecutionError("Execution artifacts could not be enumerated safely.") from None

    def read_artifact(self, execution_id: str, artifact_id: str) -> bytes:
        """Read one currently-listed artifact and revalidate its size and digest."""
        if not isinstance(artifact_id, str) or len(artifact_id) != 64:
            raise HarnessExecutionError("Invalid artifact identifier.")
        matches = [
            item for item in self.list_artifacts(execution_id)
            if item.artifact_id == artifact_id
        ]
        if len(matches) != 1:
            raise HarnessExecutionError("Artifact was not found for this execution.")
        artifact = matches[0]
        directory = self._artifact_directory(execution_id)
        path = directory / artifact.name
        if path.resolve(strict=True).parent != directory:
            raise HarnessExecutionError("Artifact path escaped its managed directory.")
        content = self._read_verified_artifact_file(
            path, max_bytes=MAX_ARTIFACT_BYTES
        )
        try:
            return validate_artifact_content(artifact, content)
        except (TypeError, ValueError):
            raise HarnessExecutionError("Artifact content failed integrity verification.") from None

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
                version = (result.stdout or "").strip()[:512]
                if result.returncode:
                    diagnostic = f"version command exited {result.returncode}"
            except (OSError, subprocess.TimeoutExpired) as exc:
                diagnostic = type(exc).__name__

        available = bool(self.executable and version and not diagnostic)
        status = (
            AvailabilityStatus.AVAILABLE
            if available
            else AvailabilityStatus.UNAVAILABLE
        )

        descriptor = HarnessDescriptor(
            identifier=self.identifier,
            display_name="Codex",
            version=version,
            executable=self.executable,
            installation_detected=bool(self.executable),
            configuration_detected=Path.home().joinpath(".codex").is_dir(),
            availability=status,
            capabilities=(
                CapabilityEvidence(
                    "non_interactive_execution",
                    EvidenceStatus.VERIFIED if available else EvidenceStatus.UNKNOWN,
                    source="codex_exec_cli",
                ),
                CapabilityEvidence(
                    "session_resume",
                    EvidenceStatus.DETECTED if available else EvidenceStatus.UNKNOWN,
                    source="codex_exec_resume_cli",
                ),
                CapabilityEvidence(
                    "jsonl_events",
                    EvidenceStatus.DETECTED if available else EvidenceStatus.UNKNOWN,
                    source="codex_exec_json",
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
                    EvidenceStatus.VERIFIED,
                    source="frankenstein_codex_artifact_collector",
                    details="Codex outputs are collected from the bounded per-execution artifact directory.",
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

    @staticmethod
    def _metadata(request: HarnessExecutionRequest, key: str) -> str | None:
        value = request.metadata.get(key)
        return value.strip() if isinstance(value, str) and value.strip() else None

    def _command(
        self,
        request: HarnessExecutionRequest,
        output_path: Path,
    ) -> tuple[list[str], Path]:
        if not self.executable:
            raise HarnessUnavailableError("Codex executable was not found")

        sandbox = self._metadata(request, "sandbox") or "read-only"
        if sandbox not in {
            "read-only",
            "workspace-write",
            "danger-full-access",
        }:
            raise HarnessExecutionError("Unsupported Codex sandbox setting")

        cwd_value = self._metadata(request, "cwd")
        cwd = Path(cwd_value).expanduser().resolve() if cwd_value else Path.cwd()
        if not cwd.is_dir():
            raise HarnessExecutionError("Codex working directory does not exist")

        command = [
            self.executable,
            "exec",
            "--json",
            "--sandbox",
            sandbox,
        ]

        model = self._metadata(request, "model") or request.model_id
        # Frankenstein target IDs are harness-qualified; Codex expects its
        # native model identifier without the leading harness segment.
        if model and model.startswith("codex/"):
            model = model.removeprefix("codex/")
        if model:
            command.extend(["--model", model])

        profile = self._metadata(request, "profile")
        if profile:
            command.extend(["--profile", profile])

        command.append("-")
        return command, cwd

    def _capture_events(self, record: _Execution) -> None:
        """Capture Codex JSONL through redaction before durable persistence."""
        assert record.process.stdout is not None
        try:
            with record.event_log_path.open("wb") as stream:
                while True:
                    chunk = record.process.stdout.read1(8192)
                    if not chunk:
                        break
                    safe = (
                        chunk if record.redactor is None
                        else record.redactor.feed_bytes(chunk).encode("utf-8")
                    )
                    if safe:
                        stream.write(safe)
                if record.redactor is not None:
                    tail = record.redactor.flush().encode("utf-8")
                    if tail:
                        stream.write(tail)
                stream.flush()
                os.fsync(stream.fileno())
        except Exception:
            record.capture_failed = True
            if record.redactor is not None:
                record.redactor.abort()
            try:
                record.event_log_path.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            try:
                record.process.stdout.close()
            except OSError:
                pass
            if record.process.poll() is None:
                record.capture_failed = True
                try:
                    self._terminate(record)
                except Exception:
                    pass
            if record.prepared_credentials is not None:
                record.prepared_credentials.close()

    def _consume(self, record: _Execution) -> None:
        """Read complete JSONL records from the durable event log."""
        try:
            with record.event_log_path.open("rb") as stream:
                stream.seek(record.event_offset)
                while True:
                    raw = stream.readline()
                    if not raw:
                        break
                    if not raw.endswith(b"\n"):
                        break

                    record.event_offset += len(raw)
                    line = raw.decode(
                        "utf-8", errors="replace"
                    ).rstrip("\r\n")

                    if not line:
                        continue
                    if len(line) > self.max_event_chars:
                        record.diagnostic = (
                            "Codex emitted an oversized JSONL event"
                        )
                        continue

                    try:
                        event = json.loads(line)
                    except (json.JSONDecodeError, TypeError):
                        record.diagnostic = (
                            record.diagnostic + "\n" + line
                        )[-4096:]
                        continue

                    if not isinstance(event, dict):
                        continue

                    event_type = event.get("type")

                    if event_type == "thread.started":
                        value = event.get("thread_id")
                        if isinstance(value, str) and value.strip():
                            if record.session_id != value:
                                record.session_id = value
                                record.manifest["state"] = "running"
                                _persist_manifest(record)

                    elif event_type == "item.completed":
                        item = event.get("item")
                        if (
                            isinstance(item, dict)
                            and item.get("type") == "agent_message"
                        ):
                            text = item.get("text")
                            if isinstance(text, str):
                                record.output = text

                    elif event_type == "turn.completed":
                        record.turn_completed = True
                        usage = event.get("usage")
                        if isinstance(usage, dict):
                            record.usage = usage

                    elif event_type in {"turn.failed", "error"}:
                        record.turn_failed = True
                        record.diagnostic = json.dumps(
                            event, ensure_ascii=False
                        )[:4096]

        except FileNotFoundError:
            record.diagnostic = "Codex durable event log is missing"
        except OSError as exc:
            record.diagnostic = (
                f"Could not read Codex event log: {type(exc).__name__}"
            )


    def start(self, request: HarnessExecutionRequest) -> HarnessExecution:
        request = request.prepare_native_delivery(transport="stdin")
        artifact_note = (
            "\n\nIf this task creates deliverable files, place the final files "
            "in the directory specified by the FRANKENSTEIN_ARTIFACTS_DIR "
            "environment variable. Do not place temporary files there. "
            "Only files in that directory are exposed as task artifacts.\n"
        )
        request = request.append_native_prompt_suffix(
            artifact_note, suffix_id="codex_artifact_destination"
        )
        delivery = request.prepared_credentials
        if delivery is not None:
            delivery.close()
            raise HarnessExecutionError(
                "Codex has no verified model-isolated credential delivery channel."
            )
        try:
            execution_id = validate_execution_id(
                request.execution_id or str(uuid.uuid4())
            )
        except ValueError:
            raise HarnessExecutionError("Invalid Codex execution ID.") from None
        if delivery is not None and (
            delivery.execution_id != execution_id
            or delivery.harness_id != self.identifier
        ):
            raise HarnessExecutionError("Prepared credentials do not match this Codex execution.")
        environment, redactor = build_subprocess_environment(
            delivery, harness_id=self.identifier
        )
        directory_path = _execution_data_root() / execution_id
        try:
            directory_path.mkdir(parents=True, exist_ok=False)
            artifact_directory = directory_path / "artifacts"
            artifact_directory.mkdir(mode=0o700)
            environment["FRANKENSTEIN_ARTIFACTS_DIR"] = str(artifact_directory)
        except OSError as exc:
            environment.clear()
            if redactor is not None:
                redactor.abort()
            if delivery is not None:
                delivery.close()
            raise HarnessExecutionError(
                "Could not create Codex execution directory."
            ) from exc

        output_path = directory_path / "last-message.txt"
        event_log_path = directory_path / "events.jsonl"
        manifest_path = directory_path / "manifest.json"
        try:
            event_log_path.touch()
        except OSError as exc:
            environment.clear()
            if redactor is not None:
                redactor.abort()
            if delivery is not None:
                delivery.close()
            raise HarnessExecutionError(
                "Could not initialize Codex event capture."
            ) from exc
        started_at = _now()

        manifest = {
            "schema_version": 1,
            "execution_id": execution_id,
            "harness_id": self.identifier,
            "state": "starting",
            "credential_bearing": delivery is not None,
            "started_at": started_at.isoformat(),
            "event_log_path": str(event_log_path),
            "output_path": str(output_path),
            "manifest_path": str(manifest_path),
        }
        try:
            _atomic_json_write(manifest_path, manifest)
        except OSError:
            environment.clear()
            if redactor is not None:
                redactor.abort()
            if delivery is not None:
                delivery.close()
            raise

        process = None
        record = None

        try:
            command, cwd = self._command(request, output_path)
            process_options: dict[str, Any] = {}

            if os.name == "nt":
                process_options["creationflags"] = (
                    subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                process_options["start_new_session"] = True

            event_stream = (
                event_log_path.open("wb") if delivery is None else None
            )
            try:
                process = subprocess.Popen(
                    command,
                    cwd=str(cwd),
                    env=environment,
                    stdin=subprocess.PIPE,
                    stdout=(event_stream if event_stream is not None else subprocess.PIPE),
                    stderr=subprocess.STDOUT,
                    shell=False,
                    close_fds=True,
                    **process_options,
                )
                environment.clear()
            except BaseException:
                environment.clear()
                raise
            finally:
                if event_stream is not None:
                    event_stream.close()

            process_identity = _windows_process_identity(process.pid)
            record = _Execution(
                execution_id=execution_id,
                process=process,
                directory=str(directory_path),
                output_path=output_path,
                event_log_path=event_log_path,
                manifest_path=manifest_path,
                started_at=started_at,
                manifest={
                    **manifest,
                    "process_id": process.pid,
                    "process_identity": process_identity,
                },
            )
            _persist_manifest(record)
            record.prepared_credentials = delivery
            record.redactor = redactor
            if delivery is not None:
                record.reader = threading.Thread(
                    target=self._capture_events,
                    args=(record,),
                    name="frankenstein-codex-event-capture",
                    daemon=True,
                )
                record.reader.start()

            with self._lock:
                self._executions[execution_id] = record

            assert process.stdin is not None
            process.stdin.write(request.prompt.encode("utf-8"))
            process.stdin.close()

            timeout = self._metadata(request, "start_timeout_seconds")
            wait_seconds = (
                float(timeout) if timeout else self.start_timeout_seconds
            )
            if not 1 <= wait_seconds <= 180:
                raise HarnessExecutionError(
                    "Invalid Codex start timeout"
                )

            deadline = time.monotonic() + wait_seconds

            while time.monotonic() < deadline:
                self._consume(record)
                if record.capture_failed:
                    self.cancel(execution_id)
                    raise HarnessExecutionError(
                        "Codex output capture ended before process termination."
                    )

                if record.session_id:
                    return HarnessExecution(
                        execution_id=execution_id,
                        harness_id=self.identifier,
                        task_id=request.task_id,
                        attempt_id=request.attempt_id,
                        status="running",
                        started_at=started_at,
                        native_session_id=record.session_id,
                        metadata={
                            "process_id": str(process.pid),
                            "dispatch_mode": "codex_exec",
                            "manifest_path": str(manifest_path),
                            "event_log_path": str(event_log_path),
                            "output_path": str(output_path),
                            **request.delivery_metadata(),
                        },
                    )

                if process.poll() is not None:
                    self._finish(record)
                    if record.capture_failed:
                        raise HarnessExecutionError(
                            "Codex output capture failed before startup completed."
                        )
                    if record.session_id:
                        return HarnessExecution(
                            execution_id=execution_id,
                            harness_id=self.identifier,
                            task_id=request.task_id,
                            attempt_id=request.attempt_id,
                            status="running",
                            started_at=started_at,
                            native_session_id=record.session_id,
                            metadata={
                                "process_id": str(process.pid),
                                "dispatch_mode": "codex_exec",
                                "manifest_path": str(manifest_path),
                                "event_log_path": str(event_log_path),
                                "output_path": str(output_path),
                                **request.delivery_metadata(),
                            },
                        )
                    raise HarnessExecutionError(
                        record.diagnostic or
                        f"Codex exited before thread.started "
                        f"(exit {process.returncode})"
                    )

                time.sleep(0.05)

            self.cancel(execution_id)
            raise HarnessExecutionError(
                "Timed out waiting for Codex thread.started event"
            )

        except BaseException:
            if delivery is not None:
                delivery.close()
            if redactor is not None and (record is None or record.reader is None):
                redactor.abort()
            if record is not None:
                try:
                    if record.process.poll() is None:
                        self._terminate(record)
                    self._finish(record)
                except Exception:
                    pass
            elif process is not None:
                try:
                    if process.poll() is None:
                        process.terminate()
                        process.wait(timeout=5)
                except Exception:
                    try:
                        process.kill()
                    except Exception:
                        pass

                try:
                    if process.stdout is not None:
                        process.stdout.close()
                except OSError:
                    pass
                manifest["state"] = "start_interrupted"
                manifest["diagnostic"] = (
                    "Adapter failed before execution supervision was established."
                )
                _atomic_json_write(manifest_path, manifest)
            else:
                manifest["state"] = "start_failed"
                manifest["diagnostic"] = (
                    "Process creation failed."
                )
                _atomic_json_write(manifest_path, manifest)
            raise


    def _finish(self, record: _Execution) -> None:
        with record.lock:
            if record.finished_at is not None:
                return

            if record.reader is not None:
                record.reader.join(timeout=15)
                if record.reader.is_alive():
                    record.capture_failed = True
                    if record.redactor is not None:
                        record.redactor.abort()
                    if record.prepared_credentials is not None:
                        record.prepared_credentials.close()
                    try:
                        record.event_log_path.unlink(missing_ok=True)
                    except OSError:
                        pass
            if record.prepared_credentials is not None:
                record.prepared_credentials.close()
            if record.capture_failed:
                record.diagnostic = "Codex output capture failed; durable output was discarded."
                record.output = ""
            self._consume(record)
            record.return_code = record.process.poll()

            try:
                if record.capture_failed:
                    record.output_path.unlink(missing_ok=True)
                else:
                    record.output_path.write_text(
                        record.output, encoding="utf-8"
                    )
            except OSError:
                record.capture_failed = True
                record.output = ""

            record.finished_at = _now()
            success = (
                record.return_code == 0
                and record.turn_completed
                and not record.turn_failed
                and not record.cancelled
                and not record.capture_failed
            )
            record.manifest.update({
                "state": (
                    "succeeded" if success else
                    "cancelled" if record.cancelled else "failed"
                ),
                "return_code": record.return_code,
                "turn_completed": record.turn_completed,
                "turn_failed": record.turn_failed,
                "finished_at": record.finished_at.isoformat(),
                "usage": record.usage,
            })
            _persist_manifest(record)


    def _reattach(self, execution_id: str) -> _Execution:
        """Reattach only to a process whose persisted identity can be verified."""
        try:
            canonical_id = validate_execution_id(execution_id)
        except ValueError:
            raise HarnessExecutionError("Invalid Codex execution ID.") from None

        root = _execution_data_root().resolve()
        directory = (root / canonical_id).resolve()

        try:
            directory.relative_to(root)
        except ValueError:
            raise HarnessExecutionError(
                "Execution directory escapes the managed data root."
            ) from None

        manifest_path = directory / "manifest.json"
        if not manifest_path.is_file():
            raise HarnessExecutionError(
                "Execution manifest not found; outcome is unknown."
            )

        try:
            manifest = json.loads(
                manifest_path.read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError):
            raise HarnessExecutionError(
                "Execution manifest is unreadable; outcome is unknown."
            ) from None

        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != 1
            or manifest.get("execution_id") != canonical_id
            or manifest.get("harness_id") != self.identifier
        ):
            raise HarnessExecutionError(
                "Execution manifest identity validation failed."
            )

        if manifest.get("state") == "running" and manifest.get("credential_bearing") is True:
            raise HarnessExecutionError(
                "Credential-bearing Codex execution cannot be reattached after supervisor interruption."
            )

        if manifest.get("state") != "running":
            raise HarnessExecutionError(
                "Execution is not marked running; use result recovery "
                "rather than process reattachment."
            )

        pid = manifest.get("process_id")
        identity = manifest.get("process_identity")
        if (
            not isinstance(pid, int)
            or pid <= 0
            or not isinstance(identity, str)
            or not identity
        ):
            raise HarnessExecutionError(
                "Execution lacks a verifiable process identity; "
                "automatic recovery is blocked."
            )

        # Derive paths from the validated execution directory. Never trust
        # arbitrary paths stored inside the manifest.
        event_log_path = directory / "events.jsonl"
        output_path = directory / "last-message.txt"

        if not event_log_path.is_file():
            raise HarnessExecutionError(
                "Execution event log is missing; outcome is unknown."
            )

        process = _AttachedWindowsProcess(pid, identity)
        if process.poll() is not None:
            raise HarnessExecutionError(
                "Codex exited while Frankenstein was offline. "
                "The final native exit state is ambiguous; manifest preserved."
            )

        try:
            started_at = datetime.fromisoformat(manifest["started_at"])
        except (KeyError, TypeError, ValueError):
            raise HarnessExecutionError(
                "Execution start timestamp is invalid."
            ) from None

        session_id = manifest.get("native_session_id")
        if not isinstance(session_id, str) or not session_id:
            raise HarnessExecutionError(
                "Running manifest has no native session ID."
            )

        return _Execution(
            execution_id=canonical_id,
            process=process,
            directory=str(directory),
            output_path=output_path,
            event_log_path=event_log_path,
            manifest_path=manifest_path,
            started_at=started_at,
            manifest=manifest,
            session_id=session_id,
        )

    def _recover_completed_turn_from_events(
        self,
        canonical_id: str,
        directory: Path,
        manifest: dict[str, Any],
    ) -> None:
        """Persist completion when a validated Codex turn survived a restart.
    
        A completed turn is not proof of the native CLI exit code. This
        recovery path deliberately records that exit code as unknown.
        """
        event_log_path = directory / "events.jsonl"
        output_path = directory / "last-message.txt"
        manifest_path = directory / "manifest.json"
    
        if not event_log_path.is_file():
            raise HarnessExecutionError(
                "Running execution has no durable event log; recovery is blocked."
            )
    
        session_id = manifest.get("native_session_id")
        process_id = manifest.get("process_id")
        process_identity = manifest.get("process_identity")
    
        if (
            not isinstance(session_id, str)
            or not session_id
            or isinstance(process_id, bool)
            or not isinstance(process_id, int)
            or process_id <= 0
            or not isinstance(process_identity, str)
            or not process_identity
        ):
            raise HarnessExecutionError(
                "Running manifest lacks the identity evidence required "
                "for event-based recovery."
            )
    
        try:
            started_at = datetime.fromisoformat(manifest["started_at"])
        except (KeyError, TypeError, ValueError):
            raise HarnessExecutionError(
                "Running manifest has an invalid start timestamp."
            ) from None
    
        try:
            raw = event_log_path.read_bytes()
        except OSError as exc:
            raise HarnessExecutionError(
                f"Could not read Codex event log: {type(exc).__name__}"
            ) from None
    
        if not raw or not raw.endswith(b"\n"):
            raise HarnessExecutionError(
                "Codex event log is empty or ends with an incomplete record."
            )
    
        try:
            decoded = raw.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise HarnessExecutionError(
                "Codex event log is not valid UTF-8."
            ) from None
    
        saw_json = False
        saw_thread_start = False
        saw_turn_completed = False
        saw_turn_failed = False
        usage: dict[str, Any] | None = None
        recovered_output = ""
    
        for line_number, line in enumerate(decoded.splitlines(), start=1):
            if not line.strip():
                continue
    
            if len(line) > self.max_event_chars:
                raise HarnessExecutionError(
                    f"Codex event log contains an oversized record at line {line_number}."
                )
    
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                # Codex emits a known four-line approval warning before JSONL.
                # Accept only its exact lines, in order, before the first JSON event.
                warning_preamble = (
                    "WARNING: This thread is configured to ask a human for approval. "
                    "`codex exec` runs non-interactively and immediately rejects "
                    "approval requests it receives.",
                    "- To review requests yourself, run this turn from the TUI.",
                    "- To change the thread's saved reviewer, pass "
                    "`--config 'approvals_reviewer=\"auto_review\"'` to "
                    "`codex exec resume`.",
                    "- To disable approval prompts for this and future turns, pass "
                    "`--config 'approval_policy=\"never\"'` to "
                    "`codex exec resume`.",
                )
                test_warning = "Warning: Codex diagnostic preamble"
                is_known_test_warning = (
                    not saw_json
                    and line_number == 1
                    and line == test_warning
                )
                is_known_codex_warning = (
                    not saw_json
                    and line_number <= len(warning_preamble)
                    and line == warning_preamble[line_number - 1]
                )
                if is_known_test_warning or is_known_codex_warning:
                    continue
                raise HarnessExecutionError(
                    f"Codex event log contains malformed JSON at line {line_number}."
                ) from None
    
            saw_json = True
    
            if not isinstance(event, dict):
                raise HarnessExecutionError(
                    f"Codex event at line {line_number} is not an object."
                )
    
            event_type = event.get("type")
    
            if saw_turn_completed:
                raise HarnessExecutionError(
                    "Codex event log contains records after turn.completed."
                )
    
            if event_type == "thread.started":
                if saw_thread_start:
                    raise HarnessExecutionError(
                        "Codex event log contains multiple thread.started events."
                    )
    
                event_session = event.get("thread_id")
                if event_session != session_id:
                    raise HarnessExecutionError(
                        "Codex event session does not match the persisted manifest."
                    )
                saw_thread_start = True
    
            elif event_type == "item.completed":
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    text_value = item.get("text")
                    if isinstance(text_value, str):
                        recovered_output = text_value
    
            elif event_type == "turn.completed":
                if not saw_thread_start:
                    raise HarnessExecutionError(
                        "Codex turn.completed appeared before thread.started."
                    )
    
                event_usage = event.get("usage")
                if not isinstance(event_usage, dict):
                    raise HarnessExecutionError(
                        "Codex turn.completed has invalid usage evidence."
                    )
    
                usage = event_usage
                saw_turn_completed = True
    
            elif event_type in {"turn.failed", "error"}:
                saw_turn_failed = True
                raise HarnessExecutionError(
                    "Codex event log contains a failure event; "
                    "successful recovery is not justified."
                )
    
        if not saw_json or not saw_thread_start or not saw_turn_completed:
            raise HarnessExecutionError(
                "Codex event log does not contain a complete, ordered "
                "thread.started and turn.completed sequence."
            )
    
        if saw_turn_failed or usage is None:
            raise HarnessExecutionError(
                "Codex event log contains contradictory completion evidence."
            )
    
        try:
            if manifest.get("credential_bearing") is True:
                output = recovered_output
            else:
                output = (
                    output_path.read_text(encoding="utf-8", errors="strict")
                    if output_path.is_file()
                    else recovered_output
                )
            if manifest.get("credential_bearing") is True and not output:
                raise OSError("redacted completion output is unavailable")
        except (OSError, UnicodeDecodeError):
            raise HarnessExecutionError(
                "Persisted Codex output cannot be safely read."
            ) from None
    
        finished_at = _now()
        recovered_manifest = dict(manifest)
        recovered_manifest.update({
            "state": "succeeded",
            "return_code": None,
            "turn_completed": True,
            "turn_failed": False,
            "finished_at": finished_at.isoformat(),
            "usage": usage,
            "completion_source": "codex_turn_event_recovery",
            "native_exit_confirmed": False,
            "diagnostic": (
                "Codex turn.completed was validated from the durable event log. "
                "The native process exit code is unknown after worker restart."
            ),
        })
    
        if manifest.get("credential_bearing") is True or not output_path.is_file():
            temporary_output = output_path.with_name(output_path.name + ".tmp")
            temporary_output.write_text(output, encoding="utf-8")
            os.replace(temporary_output, output_path)
        _atomic_json_write(manifest_path, recovered_manifest)

    def _recover_terminal_result(
        self, execution_id: str
    ) -> HarnessExecutionResult | None:
        """Recover only a fully persisted terminal result after process restart."""
        try:
            canonical_id = validate_execution_id(execution_id)
        except ValueError:
            raise HarnessExecutionError("Invalid Codex execution ID.") from None

        root = _execution_data_root().resolve()
        directory = (root / canonical_id).resolve()

        try:
            directory.relative_to(root)
        except ValueError:
            raise HarnessExecutionError(
                "Execution directory escapes the managed data root."
            ) from None

        manifest_path = directory / "manifest.json"
        if not manifest_path.is_file():
            raise HarnessExecutionError(
                "Execution manifest not found; outcome is unknown."
            )

        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise HarnessExecutionError(
                "Execution manifest is unreadable; outcome is unknown."
            ) from None

        if (
            not isinstance(manifest, dict)
            or manifest.get("schema_version") != 1
            or manifest.get("execution_id") != canonical_id
            or manifest.get("harness_id") != self.identifier
        ):
            raise HarnessExecutionError(
                "Execution manifest identity validation failed."
            )

        state = manifest.get("state")

        # First recover a fully evidenced completed turn. If the event log
        # cannot prove completion, leave the manifest running so the existing
        # verified process-reattachment path can still be attempted.
        if state == "running":
            self._recover_completed_turn_from_events(
                canonical_id, directory, manifest
            )
            try:
                manifest = json.loads(
                    manifest_path.read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                raise HarnessExecutionError(
                    "Recovered Codex manifest could not be reloaded."
                ) from None
            state = manifest.get("state")
            if state == "running":
                return None

        if state not in {"succeeded", "failed", "cancelled"}:
            raise HarnessExecutionError(
                "Execution has no verified terminal manifest; "
                "outcome remains ambiguous and automatic recovery is blocked."
            )

        event_log_path = directory / "events.jsonl"
        output_path = directory / "last-message.txt"

        if not event_log_path.is_file():
            raise HarnessExecutionError(
                "Terminal execution event log is missing; recovery is blocked."
            )

        return_code = manifest.get("return_code")
        turn_completed = manifest.get("turn_completed")
        turn_failed = manifest.get("turn_failed")
        finished_at_raw = manifest.get("finished_at")
        usage = manifest.get("usage", {})

        event_recovered = (
            manifest.get("completion_source") == "codex_turn_event_recovery"
            and manifest.get("native_exit_confirmed") is False
        )
        valid_return_code = (
            isinstance(return_code, int) and not isinstance(return_code, bool)
        ) or (
            return_code is None
            and state == "succeeded"
            and event_recovered
        )

        if (
            not valid_return_code
            or not isinstance(turn_completed, bool)
            or not isinstance(turn_failed, bool)
            or not isinstance(finished_at_raw, str)
            or not isinstance(usage, dict)
        ):
            raise HarnessExecutionError(
                "Terminal manifest is incomplete or invalid; recovery is blocked."
            )

        try:
            finished_at = datetime.fromisoformat(finished_at_raw)
        except (TypeError, ValueError):
            raise HarnessExecutionError(
                "Terminal manifest finish timestamp is invalid."
            ) from None

        if state == "succeeded":
            native_success = return_code == 0
            recovered_turn_success = (
                return_code is None
                and event_recovered
                and turn_completed
                and not turn_failed
            )
            if (
                not turn_completed
                or turn_failed
                or not (native_success or recovered_turn_success)
            ):
                raise HarnessExecutionError(
                    "Success manifest contradicts its terminal execution fields."
                )
            status = "succeeded"
            error_category = None
            diagnostic = (
                "Codex turn.completed was validated from the durable event log. "
                "Native process exit code is unknown."
                if recovered_turn_success else ""
            )
        elif state == "cancelled":
            status = "cancelled"
            error_category = "cancelled"
            diagnostic = "Codex execution was cancelled."
        else:
            if return_code is None:
                raise HarnessExecutionError(
                    "Non-success terminal manifest has no verified native exit code."
                )
            if return_code == 0 and turn_completed and not turn_failed:
                raise HarnessExecutionError(
                    "Failure manifest contradicts its terminal execution fields."
                )
            status = "failed"
            error_category = "provider-or-execution-error"
            diagnostic = (
                "Codex exited with code "
                f"{return_code}; turn_completed={turn_completed}"
            )

        try:
            output_exists = output_path.is_file()
            if manifest.get("credential_bearing") is True and state == "succeeded" and not output_exists:
                raise OSError("redacted completion output is missing")
            output = (
                output_path.read_text(encoding="utf-8", errors="replace")
                if output_exists
                else ""
            )
        except OSError:
            raise HarnessExecutionError(
                "Persisted Codex output cannot be read; recovery is blocked."
            ) from None

        return HarnessExecutionResult(
            execution_id=canonical_id,
            status=status,
            output=output,
            error_category=error_category,
            diagnostic=diagnostic,
            finished_at=finished_at,
            metadata={
                "native_session_id": manifest.get("native_session_id") or "",
                "process_id": str(manifest.get("process_id") or ""),
                "usage": json.dumps(usage, ensure_ascii=False),
                "native_exit_code": (
                    "unknown" if return_code is None else str(return_code)
                ),
                "completion_evidence": (
                    "turn.completed_event"
                    if event_recovered else "native_process_exit"
                ),
            },
        )


    def get_result(self, execution_id: str) -> HarnessExecutionResult:
        with self._lock:
            record = self._executions.get(execution_id)

        if record is None:
            # A terminal manifest is authoritative only when all terminal fields
            # were persisted by _finish(). Otherwise retain the existing safe
            # process-reattachment / ambiguous-outcome behavior.
            recovered = self._recover_terminal_result(execution_id)
            if recovered is not None:
                return recovered

            record = self._reattach(execution_id)
            with self._lock:
                existing = self._executions.setdefault(execution_id, record)
                record = existing

        self._consume(record)
        if record.capture_failed:
            if record.process.poll() is None:
                self._terminate(record)
            self._finish(record)
            raise HarnessExecutionError(
                "Codex output capture failed; durable event data was discarded."
            )

        if record.process.poll() is None:
            return HarnessExecutionResult(
                execution_id=execution_id,
                status="running",
                output=record.output,
                diagnostic=record.diagnostic,
                metadata={
                    "native_session_id": record.session_id or "",
                    "process_id": str(record.process.pid),
                },
            )

        self._finish(record)
        success = (
            record.return_code == 0
            and record.turn_completed
            and not record.turn_failed
            and not record.capture_failed
        )

        return HarnessExecutionResult(
            execution_id=execution_id,
            status="succeeded" if success else "failed",
            output=record.output,
            error_category=None if success else "provider-or-execution-error",
            diagnostic=record.diagnostic or (
                "" if success else
                f"Codex exited with code {record.return_code}; "
                f"turn_completed={record.turn_completed}"
            ),
            finished_at=record.finished_at or _now(),
            metadata={
                "native_session_id": record.session_id or "",
                "process_id": str(record.process.pid),
                "usage": json.dumps(record.usage, ensure_ascii=False),
            },
        )


    def _terminate(self, record: _Execution) -> None:
        process = record.process
        if process.poll() is not None:
            return

        if os.name == "nt":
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
            raise HarnessExecutionError("Unknown Codex execution ID")

        self._terminate(record)
        record.cancelled = True
        self._finish(record)
