"""Build a non-secret durable manifest from inspected live process identities."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Sequence

from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_process_supervision import SupervisorManifest
from integrations.windows_process_identity import WindowsProcessIdentity


class SupervisorManifestBuildError(RuntimeError):
    """A live process could not be represented by a trustworthy manifest."""


def _file_digest(volume_serial: int, file_index: int) -> str:
    if type(volume_serial) is not int or volume_serial < 0:
        raise SupervisorManifestBuildError("Process image volume identity is invalid.")
    if type(file_index) is not int or file_index <= 0:
        raise SupervisorManifestBuildError("Process image file identity is invalid.")
    return hashlib.sha256(f"{volume_serial:016x}:{file_index:016x}".encode("ascii")).hexdigest()


def _process_created_ns(identity: WindowsProcessIdentity) -> int:
    value = identity.creation_time_100ns
    if type(value) is not int or value <= 0:
        raise SupervisorManifestBuildError("Process creation time is invalid.")
    # Windows FILETIME ticks are 100ns intervals since 1601; this field stores
    # the exact tick count scaled to nanoseconds, not a Unix epoch timestamp.
    return value * 100


def build_supervisor_manifest(
    *,
    inspector: Any,
    supervisor_pid: int,
    child_pid: int,
    command: Sequence[str],
    working_directory: Path,
    working_directory_identity: WindowsDirectoryIdentity,
    execution_id: str,
    supervisor_instance_id: str,
    endpoint_id: str,
    output_relative_path: str,
    output_limit_bytes: int,
    task_id: str,
    attempt_id: str,
    harness_id: str,
    worker_id: str,
) -> SupervisorManifest:
    """Inspect both owned processes and hash launch metadata without persisting it.

    The caller must supply handles/identities from the already-verified
    supervision root and working directory. Raw argv is never stored; its
    canonical JSON digest is recorded instead.
    """
    if not callable(getattr(inspector, "inspect", None)):
        raise TypeError("inspector must provide inspect(pid)")
    if isinstance(command, (str, bytes)) or not isinstance(command, Sequence) or not command:
        raise SupervisorManifestBuildError("Command must be a non-empty argument sequence.")
    if any(not isinstance(arg, str) or "\x00" in arg for arg in command):
        raise SupervisorManifestBuildError("Command arguments are invalid.")
    if not isinstance(working_directory, Path) or not working_directory.is_absolute():
        raise SupervisorManifestBuildError("Working directory must be absolute.")
    if not isinstance(working_directory_identity, WindowsDirectoryIdentity):
        raise TypeError("working_directory_identity must be a verified directory identity")
    try:
        supervisor = inspector.inspect(supervisor_pid)
        child = inspector.inspect(child_pid)
    except Exception as exc:
        raise SupervisorManifestBuildError("Could not inspect supervisor and child process identities.") from exc
    if not isinstance(supervisor, WindowsProcessIdentity) or not isinstance(child, WindowsProcessIdentity):
        raise SupervisorManifestBuildError("Process inspector returned an invalid identity.")
    if supervisor.pid != supervisor_pid or child.pid != child_pid:
        raise SupervisorManifestBuildError("Inspected process PID does not match the requested PID.")
    executable = child.image_path
    if not isinstance(executable, str) or not executable:
        raise SupervisorManifestBuildError("Child executable path is unavailable.")
    try:
        argv_bytes = json.dumps(list(command), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise SupervisorManifestBuildError("Command metadata cannot be canonicalized.") from exc
    argv_digest = hashlib.sha256(argv_bytes).hexdigest()
    return SupervisorManifest(
        execution_id=execution_id,
        supervisor_instance_id=supervisor_instance_id,
        endpoint_id=endpoint_id,
        supervisor_pid=supervisor.pid,
        supervisor_created_at_ns=_process_created_ns(supervisor),
        child_pid=child.pid,
        child_created_at_ns=_process_created_ns(child),
        executable_path=str(Path(executable)),
        executable_file_id=_file_digest(child.image_volume_serial, child.image_file_index),
        argv_sha256=argv_digest,
        working_directory_file_id=_file_digest(
            working_directory_identity.volume_serial,
            working_directory_identity.file_index,
        ),
        output_relative_path=output_relative_path,
        output_limit_bytes=output_limit_bytes,
        capture_sequence=0,
        task_id=task_id,
        attempt_id=attempt_id,
        harness_id=harness_id,
        worker_id=worker_id,
        state="starting",
    )
