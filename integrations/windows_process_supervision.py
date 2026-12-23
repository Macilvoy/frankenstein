"""Strict, non-secret records for the Windows native-process supervisor.

This module is platform-neutral so its serialization contract can be tested
without Windows. It does not launch, attach to, inspect, or terminate processes.
Those operations require the native Windows supervisor implementation.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Any

from integrations.windows_acl import protected_dacl_sddl_matches

MANIFEST_VERSION = 1
MAX_MANIFEST_BYTES = 64 * 1024
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,255}$")
_STATES = frozenset({"starting", "running", "terminal", "uncertain"})


class SupervisorManifestError(ValueError):
    """A supervision record is malformed or unsafe to consume."""


class SupervisorJournalDiscoveryError(SupervisorManifestError):
    """A journal scan failed at a bounded, non-secret operation stage."""

    _CODES = frozenset({
        "journal_directory_verify_failed",
        "journal_enumeration_failed",
        "journal_record_verification_failed",
    })

    def __init__(self, code: str) -> None:
        if code not in self._CODES:
            raise ValueError("Unsupported journal discovery error code.")
        super().__init__("Authenticated journal discovery failed.")
        self.code = code


def _apply_created_file_dacl(adapter: Any, handle: Any, expected_sddl: str) -> None:
    """Apply and verify the attested protected DACL on a newly-created file.

    NtCreateFile inherits the parent DACL but does not mark the child's DACL
    protected. Stores therefore set the exact installer-attested DACL through
    the still-open create handle before writing any durable payload.
    """
    actual = adapter.read_file_handle_dacl_sddl(handle)
    if protected_dacl_sddl_matches(actual, expected_sddl):
        return
    # A newly-created child normally inherits the exact ACE list but Windows
    # clears SE_DACL_PROTECTED. Accept only that precise inherited form (with
    # the auto-inherited marker optionally present); never repair changed ACEs.
    if actual.startswith("D:AI"):
        inherited_body = actual[4:]
    elif actual.startswith("D:"):
        inherited_body = actual[2:]
    else:
        inherited_body = ""
    ace_pattern = re.compile(r"\(([^()]*)\)")
    matches = list(ace_pattern.finditer(inherited_body))
    inherited_aces: list[str] = []
    if matches and "".join(match.group(0) for match in matches) == inherited_body:
        for match in matches:
            fields = match.group(1).split(";")
            if len(fields) != 6 or fields[1] not in {"", "ID"}:
                inherited_aces = []
                break
            # OI/CI directory ACEs become ID-only ACEs on child files.
            # Strip only that inheritance marker before comparing the exact
            # ordered ACE list to the attested file policy.
            fields[1] = ""
            inherited_aces.append("(" + ";".join(fields) + ")")
    inherited_as_protected = "D:P" + "".join(inherited_aces) if inherited_aces else ""
    if not protected_dacl_sddl_matches(inherited_as_protected, expected_sddl):
        raise SupervisorManifestError("Created file DACL is outside the attested policy.")
    writer = getattr(adapter, "write_file_handle_dacl_sddl", None)
    if not callable(writer):
        raise SupervisorManifestError("Adapter cannot protect a newly-created file DACL.")
    writer(handle, expected_sddl)
    if not protected_dacl_sddl_matches(
        adapter.read_file_handle_dacl_sddl(handle), expected_sddl,
    ):
        raise SupervisorManifestError("Created file DACL does not match protected policy.")


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.fullmatch(value):
        raise SupervisorManifestError(f"{field} is invalid.")
    return value


def _positive_int(value: object, field: str) -> int:
    if type(value) is not int or value <= 0:
        raise SupervisorManifestError(f"{field} must be a positive integer.")
    return value


def _digest(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise SupervisorManifestError(f"{field} must be a lowercase SHA-256 digest.")
    return value


def _absolute_windows_path(value: object, field: str) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise SupervisorManifestError(f"{field} must be an absolute Windows path.")
    path = PureWindowsPath(value)
    if not path.is_absolute() or not path.drive:
        raise SupervisorManifestError(f"{field} must be an absolute Windows path.")
    return str(path)


def _relative_spool_path(value: object) -> str:
    if not isinstance(value, str) or not value or "\x00" in value:
        raise SupervisorManifestError("output_relative_path is invalid.")
    # Treat both slash styles as separators, regardless of host OS.
    normalized = value.replace("\\", "/")
    parts = normalized.split("/")
    if normalized.startswith("/") or any(part in {"", ".", ".."} for part in parts):
        raise SupervisorManifestError("output_relative_path must stay below the supervision root.")
    if ":" in parts[0]:
        raise SupervisorManifestError("output_relative_path cannot contain a drive.")
    return normalized


@dataclass(frozen=True, slots=True)
class SupervisorManifest:
    execution_id: str
    supervisor_instance_id: str
    endpoint_id: str
    supervisor_pid: int
    supervisor_created_at_ns: int
    child_pid: int
    child_created_at_ns: int
    executable_path: str
    executable_file_id: str
    argv_sha256: str
    working_directory_file_id: str
    output_relative_path: str
    output_limit_bytes: int
    capture_sequence: int
    task_id: str
    attempt_id: str
    harness_id: str
    worker_id: str
    state: str = "starting"
    version: int = MANIFEST_VERSION

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != MANIFEST_VERSION:
            raise SupervisorManifestError("Unsupported supervisor manifest version.")
        for field in (
            "execution_id", "supervisor_instance_id", "endpoint_id",
            "task_id", "attempt_id", "harness_id", "worker_id",
        ):
            _identifier(getattr(self, field), field)
        for field in (
            "supervisor_pid", "supervisor_created_at_ns", "child_pid",
            "child_created_at_ns", "output_limit_bytes",
        ):
            _positive_int(getattr(self, field), field)
        if type(self.capture_sequence) is not int or self.capture_sequence < 0:
            raise SupervisorManifestError("capture_sequence must be a non-negative integer.")
        _absolute_windows_path(self.executable_path, "executable_path")
        _digest(self.executable_file_id, "executable_file_id")
        _digest(self.argv_sha256, "argv_sha256")
        _digest(self.working_directory_file_id, "working_directory_file_id")
        _relative_spool_path(self.output_relative_path)
        if self.state not in _STATES:
            raise SupervisorManifestError("state is invalid.")

    def to_json(self) -> bytes:
        payload = {
            "version": self.version,
            "execution_id": self.execution_id,
            "supervisor_instance_id": self.supervisor_instance_id,
            "endpoint_id": self.endpoint_id,
            "supervisor_pid": self.supervisor_pid,
            "supervisor_created_at_ns": self.supervisor_created_at_ns,
            "child_pid": self.child_pid,
            "child_created_at_ns": self.child_created_at_ns,
            "executable_path": self.executable_path,
            "executable_file_id": self.executable_file_id,
            "argv_sha256": self.argv_sha256,
            "working_directory_file_id": self.working_directory_file_id,
            "output_relative_path": self.output_relative_path,
            "output_limit_bytes": self.output_limit_bytes,
            "capture_sequence": self.capture_sequence,
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "harness_id": self.harness_id,
            "worker_id": self.worker_id,
            "state": self.state,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_MANIFEST_BYTES:
            raise SupervisorManifestError("Supervisor manifest exceeds the size limit.")
        return encoded

    @classmethod
    def from_json(cls, raw: bytes | str) -> "SupervisorManifest":
        if isinstance(raw, str):
            try:
                encoded = raw.encode("utf-8")
            except UnicodeError as exc:
                raise SupervisorManifestError("Manifest is not valid UTF-8.") from exc
        elif isinstance(raw, bytes):
            encoded = raw
        else:
            raise SupervisorManifestError("Manifest must be bytes or text.")
        if len(encoded) > MAX_MANIFEST_BYTES:
            raise SupervisorManifestError("Supervisor manifest exceeds the size limit.")

        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise SupervisorManifestError("Manifest contains duplicate fields.")
                result[key] = value
            return result

        try:
            value = json.loads(encoded.decode("utf-8"), object_pairs_hook=unique_object)
        except SupervisorManifestError:
            raise
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise SupervisorManifestError("Manifest is not valid UTF-8 JSON.") from exc
        if not isinstance(value, dict):
            raise SupervisorManifestError("Manifest must be a JSON object.")
        expected = {
            "version", "execution_id", "supervisor_instance_id", "endpoint_id",
            "supervisor_pid", "supervisor_created_at_ns", "child_pid",
            "child_created_at_ns", "executable_path", "executable_file_id",
            "argv_sha256", "working_directory_file_id", "output_relative_path",
            "output_limit_bytes", "capture_sequence", "task_id", "attempt_id",
            "harness_id", "worker_id", "state",
        }
        if set(value) != expected:
            raise SupervisorManifestError("Manifest has missing or unknown fields.")
        try:
            return cls(**value)
        except TypeError as exc:
            raise SupervisorManifestError("Manifest fields have invalid types.") from exc


def sha256_identity(value: bytes) -> str:
    """Return a stable digest for already-canonicalized, non-secret identity bytes."""
    if not isinstance(value, bytes):
        raise TypeError("value must be bytes")
    return hashlib.sha256(value).hexdigest()


# The reconnect capability is carried only inside authenticated IPC requests.
# It is deliberately absent from SupervisorManifest and task/attempt metadata.
_CAPABILITY_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_OPERATIONS = frozenset({"status", "read_output", "cancel", "ack_terminal"})
MAX_IPC_MESSAGE_BYTES = 1024 * 1024
MAX_OUTPUT_READ_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True)
class SupervisorRequest:
    """Strict worker-to-supervisor request; capability is execution-scoped."""

    request_id: str
    execution_id: str
    capability: str
    operation: str
    after_sequence: int | None = None
    max_bytes: int | None = None
    version: int = MANIFEST_VERSION

    def __post_init__(self) -> None:
        if type(self.version) is not int or self.version != MANIFEST_VERSION:
            raise SupervisorManifestError("Unsupported IPC protocol version.")
        if not isinstance(self.request_id, str) or not _REQUEST_ID_RE.fullmatch(self.request_id):
            raise SupervisorManifestError("request_id must be a lowercase UUID hex string.")
        _identifier(self.execution_id, "execution_id")
        if not isinstance(self.capability, str) or not _CAPABILITY_RE.fullmatch(self.capability):
            raise SupervisorManifestError("capability must be a 256-bit URL-safe token.")
        if self.operation not in _OPERATIONS:
            raise SupervisorManifestError("IPC operation is invalid.")
        if self.operation == "read_output":
            if type(self.after_sequence) is not int or self.after_sequence < 0:
                raise SupervisorManifestError("after_sequence must be a non-negative integer.")
            if type(self.max_bytes) is not int or not 1 <= self.max_bytes <= MAX_OUTPUT_READ_BYTES:
                raise SupervisorManifestError("max_bytes is outside the permitted output-read bound.")
        elif self.after_sequence is not None or self.max_bytes is not None:
            raise SupervisorManifestError("Output-read fields are valid only for read_output.")

    def to_json(self) -> bytes:
        payload = {
            "version": self.version,
            "request_id": self.request_id,
            "execution_id": self.execution_id,
            "capability": self.capability,
            "operation": self.operation,
            "after_sequence": self.after_sequence,
            "max_bytes": self.max_bytes,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if len(encoded) > MAX_IPC_MESSAGE_BYTES:
            raise SupervisorManifestError("IPC request exceeds the message-size limit.")
        return encoded

    @classmethod
    def from_json(cls, raw: bytes | str) -> "SupervisorRequest":
        if isinstance(raw, str):
            try:
                encoded = raw.encode("utf-8")
            except UnicodeError as exc:
                raise SupervisorManifestError("IPC request is not valid UTF-8.") from exc
        elif isinstance(raw, bytes):
            encoded = raw
        else:
            raise SupervisorManifestError("IPC request must be bytes or text.")
        if len(encoded) > MAX_IPC_MESSAGE_BYTES:
            raise SupervisorManifestError("IPC request exceeds the message-size limit.")

        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise SupervisorManifestError("IPC request contains duplicate fields.")
                result[key] = value
            return result

        try:
            value = json.loads(encoded.decode("utf-8"), object_pairs_hook=unique_object)
        except SupervisorManifestError:
            raise
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise SupervisorManifestError("IPC request is not valid UTF-8 JSON.") from exc
        expected = {
            "version", "request_id", "execution_id", "capability",
            "operation", "after_sequence", "max_bytes",
        }
        if not isinstance(value, dict) or set(value) != expected:
            raise SupervisorManifestError("IPC request has missing or unknown fields.")
        try:
            return cls(**value)
        except TypeError as exc:
            raise SupervisorManifestError("IPC request fields have invalid types.") from exc



_DPAPI_ENTROPY_PREFIX = b"frankenstein/windows-supervisor/reconnect/v1\x00"


def _dpapi_entropy(execution_id: str) -> bytes:
    _identifier(execution_id, "execution_id")
    return hashlib.sha256(_DPAPI_ENTROPY_PREFIX + execution_id.encode("ascii")).digest()


def protect_reconnect_capability(
    capability: bytes, *, execution_id: str, win32crypt: Any | None = None
) -> bytes:
    """Protect one 256-bit reconnect capability with current-user Windows DPAPI.

    Optional entropy binds ciphertext to the execution ID. DPAPI uses the
    current Windows user's profile; callers must separately protect the
    containing directory and file with restrictive DACLs.
    """
    if not isinstance(capability, bytes) or len(capability) != 32:
        raise SupervisorManifestError("Reconnect capability must contain exactly 32 bytes.")
    if win32crypt is None:
        import os
        if os.name != "nt":
            raise OSError("DPAPI reconnect protection is available only on Windows.")
        try:
            import win32crypt as _win32crypt
        except ImportError as exc:
            raise RuntimeError("Install the optional Windows pywin32 dependencies for DPAPI.") from exc
        win32crypt = _win32crypt
    entropy = _dpapi_entropy(execution_id)
    try:
        protected = win32crypt.CryptProtectData(
            capability, "Frankenstein reconnect capability", entropy,
            None, None, 0x1
        )
    except Exception as exc:
        raise SupervisorManifestError("Windows DPAPI could not protect the reconnect capability.") from exc
    if not isinstance(protected, bytes) or not protected:
        raise SupervisorManifestError("Windows DPAPI returned an invalid protected capability.")
    return protected


def unprotect_reconnect_capability(
    protected: bytes, *, execution_id: str, win32crypt: Any | None = None
) -> bytes:
    """Unprotect a capability only for the current user and bound execution."""
    if not isinstance(protected, bytes) or not protected or len(protected) > 64 * 1024:
        raise SupervisorManifestError("Protected reconnect capability is invalid.")
    if win32crypt is None:
        import os
        if os.name != "nt":
            raise OSError("DPAPI reconnect protection is available only on Windows.")
        try:
            import win32crypt as _win32crypt
        except ImportError as exc:
            raise RuntimeError("Install the optional Windows pywin32 dependencies for DPAPI.") from exc
        win32crypt = _win32crypt
    entropy = _dpapi_entropy(execution_id)
    try:
        _description, capability = win32crypt.CryptUnprotectData(
            protected, entropy, None, None, 0x1
        )
    except Exception as exc:
        raise SupervisorManifestError("Windows DPAPI could not unprotect the reconnect capability.") from exc
    if not isinstance(capability, bytes) or len(capability) != 32:
        raise SupervisorManifestError("Unprotected reconnect capability has an invalid length.")
    return capability


class WindowsReconnectCapabilityStore:
    """Persist DPAPI blobs beneath a caller-verified, handle-anchored directory.

    The caller supplies the expected directory identity and exact protected
    DACL SDDL established by its provisioning transaction. Files are created
    relative to that open directory handle, never by pathname. Existing or
    incomplete files are never overwritten or silently repaired.
    """

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _READ_CONTROL = 0x00020000
    _FILE_READ_ATTRIBUTES = 0x00000080
    _SYNCHRONIZE = 0x00100000

    def __init__(
        self,
        adapter: Any,
        directory_handle: Any,
        *,
        expected_directory_identity: Any,
        expected_directory_dacl_sddl: str,
        expected_file_dacl_sddl: str,
    ) -> None:
        if not isinstance(expected_directory_dacl_sddl, str) or not expected_directory_dacl_sddl:
            raise SupervisorManifestError("A verified protected directory DACL is required.")
        if not isinstance(expected_file_dacl_sddl, str) or not expected_file_dacl_sddl:
            raise SupervisorManifestError("A verified protected file DACL is required.")
        self._adapter = adapter
        self._directory = directory_handle
        self._directory_identity = expected_directory_identity
        self._directory_dacl = expected_directory_dacl_sddl
        self._file_dacl = expected_file_dacl_sddl
        self._verify_directory()

    def _verify_directory(self) -> None:
        adapter = self._adapter
        if not adapter.handle_is_directory(self._directory):
            raise SupervisorManifestError("Capability storage root is not a directory.")
        if adapter.handle_is_reparse_point(self._directory):
            raise SupervisorManifestError("Capability storage root cannot be a reparse point.")
        if adapter.handle_identity(self._directory) != self._directory_identity:
            raise SupervisorManifestError("Capability storage root identity changed.")
        if not protected_dacl_sddl_matches(
            adapter.read_handle_dacl_sddl(self._directory), self._directory_dacl,
        ):
            raise SupervisorManifestError("Capability storage root DACL does not match policy.")

    @staticmethod
    def _filename(execution_id: str) -> str:
        _identifier(execution_id, "execution_id")
        return "reconnect-" + hashlib.sha256(execution_id.encode("ascii")).hexdigest() + ".dpapi"

    @staticmethod
    def _write_all(fd: int, payload: bytes) -> None:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            if written <= 0:
                raise OSError("Capability blob write made no progress.")
            view = view[written:]
        os.fsync(fd)

    @staticmethod
    def _read_all(fd: int, limit: int) -> bytes:
        chunks: list[bytes] = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 4096))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        result = b"".join(chunks)
        if len(result) > limit:
            raise SupervisorManifestError("Stored capability blob exceeds its size limit.")
        return result

    def store(self, execution_id: str, capability: bytes, *, win32crypt: Any | None = None) -> str:
        """Create, flush, reopen, and verify one protected capability blob."""
        self._verify_directory()
        protected = protect_reconnect_capability(
            capability, execution_id=execution_id, win32crypt=win32crypt
        )
        name = self._filename(execution_id)
        access = (
            self._GENERIC_READ | self._GENERIC_WRITE | self._READ_CONTROL
            | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE | 0x00040000
        )
        created = self._adapter.create_file_child(
            self._directory, name, desired_access=access
        )
        try:
            if self._adapter.file_handle_is_reparse_point(created):
                raise SupervisorManifestError("Created capability file is a reparse point.")
            if not self._adapter.file_handle_is_regular(created):
                raise SupervisorManifestError("Capability target is not a regular file.")
            _apply_created_file_dacl(self._adapter, created, self._file_dacl)
            created_identity = self._adapter.file_handle_identity(created)
            fd = self._adapter.file_handle_open_fd(created, os.O_RDWR)
            try:
                self._write_all(fd, protected)
            finally:
                os.close(fd)
        finally:
            created.close()

        # Reopen by the same trusted parent handle; no pathname resolution.
        self._verify_directory()
        reopened = self._adapter.open_file_child(
            self._directory, name,
            desired_access=self._GENERIC_READ | self._READ_CONTROL
            | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE,
        )
        try:
            if self._adapter.file_handle_is_reparse_point(reopened):
                raise SupervisorManifestError("Stored capability file became a reparse point.")
            if not self._adapter.file_handle_is_regular(reopened):
                raise SupervisorManifestError("Stored capability is not a regular file.")
            if self._adapter.file_handle_identity(reopened) != created_identity:
                raise SupervisorManifestError("Stored capability file identity changed.")
            if not protected_dacl_sddl_matches(
                self._adapter.read_file_handle_dacl_sddl(reopened), self._file_dacl,
            ):
                raise SupervisorManifestError("Stored capability file DACL does not match policy.")
            fd = self._adapter.file_handle_open_fd(reopened, os.O_RDONLY)
            try:
                actual = self._read_all(fd, 64 * 1024)
            finally:
                os.close(fd)
            if actual != protected:
                raise SupervisorManifestError("Stored capability read-back verification failed.")
        finally:
            reopened.close()
        return name

    def load(self, execution_id: str, *, win32crypt: Any | None = None) -> bytes:
        """Read only a verified regular file and DPAPI-unprotect for its execution."""
        self._verify_directory()
        name = self._filename(execution_id)
        handle = self._adapter.open_file_child(
            self._directory, name,
            desired_access=self._GENERIC_READ | self._READ_CONTROL
            | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE,
        )
        try:
            if self._adapter.file_handle_is_reparse_point(handle):
                raise SupervisorManifestError("Stored capability is a reparse point.")
            if not self._adapter.file_handle_is_regular(handle):
                raise SupervisorManifestError("Stored capability is not a regular file.")
            if not protected_dacl_sddl_matches(
                self._adapter.read_file_handle_dacl_sddl(handle), self._file_dacl,
            ):
                raise SupervisorManifestError("Stored capability file DACL does not match policy.")
            fd = self._adapter.file_handle_open_fd(handle, os.O_RDONLY)
            try:
                protected = self._read_all(fd, 64 * 1024)
            finally:
                os.close(fd)
        finally:
            handle.close()
        if not protected:
            raise SupervisorManifestError("Stored capability blob is empty or incomplete.")
        return unprotect_reconnect_capability(
            protected, execution_id=execution_id, win32crypt=win32crypt
        )


class WindowsSupervisorManifestStore:
    """Create-once manifest storage anchored to a verified supervision root.

    Each execution has one immutable manifest file. Updates are deliberately
    not supported: future lifecycle transitions must use separately versioned
    records so a crash cannot leave an in-place JSON rewrite ambiguous.
    """

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _READ_CONTROL = 0x00020000
    _FILE_READ_ATTRIBUTES = 0x00000080
    _SYNCHRONIZE = 0x00100000

    def __init__(
        self,
        adapter: Any,
        directory_handle: Any,
        *,
        expected_directory_identity: Any,
        expected_directory_dacl_sddl: str,
        expected_file_dacl_sddl: str,
    ) -> None:
        if not expected_directory_dacl_sddl or not isinstance(expected_directory_dacl_sddl, str):
            raise SupervisorManifestError("A verified manifest-root DACL is required.")
        if not expected_file_dacl_sddl or not isinstance(expected_file_dacl_sddl, str):
            raise SupervisorManifestError("A verified manifest-file DACL is required.")
        self._adapter = adapter
        self._directory = directory_handle
        self._directory_identity = expected_directory_identity
        self._directory_dacl = expected_directory_dacl_sddl
        self._file_dacl = expected_file_dacl_sddl
        self._verify_directory()

    def _verify_directory(self) -> None:
        if not self._adapter.handle_is_directory(self._directory):
            raise SupervisorManifestError("Manifest storage root is not a directory.")
        if self._adapter.handle_is_reparse_point(self._directory):
            raise SupervisorManifestError("Manifest storage root is a reparse point.")
        if self._adapter.handle_identity(self._directory) != self._directory_identity:
            raise SupervisorManifestError("Manifest storage root identity changed.")
        if not protected_dacl_sddl_matches(
            self._adapter.read_handle_dacl_sddl(self._directory), self._directory_dacl,
        ):
            raise SupervisorManifestError("Manifest storage root DACL changed.")

    @staticmethod
    def _filename(execution_id: str) -> str:
        _identifier(execution_id, "execution_id")
        return "manifest-" + hashlib.sha256(execution_id.encode("ascii")).hexdigest() + ".json"

    @staticmethod
    def _write_all(fd: int, payload: bytes) -> None:
        view = memoryview(payload)
        while view:
            count = os.write(fd, view)
            if count <= 0:
                raise OSError("Manifest write made no progress.")
            view = view[count:]
        os.fsync(fd)

    @staticmethod
    def _read_all(fd: int) -> bytes:
        chunks: list[bytes] = []
        remaining = MAX_MANIFEST_BYTES + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 4096))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        result = b"".join(chunks)
        if len(result) > MAX_MANIFEST_BYTES:
            raise SupervisorManifestError("Stored manifest exceeds its size limit.")
        return result

    def _open_verified(self, name: str, access: int) -> Any:
        handle = self._adapter.open_file_child(
            self._directory, name, desired_access=access
        )
        try:
            if self._adapter.file_handle_is_reparse_point(handle):
                raise SupervisorManifestError("Manifest file is a reparse point.")
            if not self._adapter.file_handle_is_regular(handle):
                raise SupervisorManifestError("Manifest target is not a regular file.")
            if not protected_dacl_sddl_matches(
                self._adapter.read_file_handle_dacl_sddl(handle), self._file_dacl,
            ):
                raise SupervisorManifestError("Manifest file DACL does not match policy.")
            return handle
        except BaseException:
            handle.close()
            raise

    @staticmethod
    def _authenticated_payload(manifest: SupervisorManifest, capability: bytes) -> bytes:
        if not isinstance(capability, bytes) or len(capability) != 32:
            raise SupervisorManifestError("Manifest authentication requires a 32-byte execution capability.")
        payload = manifest.to_json()
        mac = hmac.new(
            capability,
            b"frankenstein-supervisor-manifest-v1\\x00"
            + manifest.execution_id.encode("ascii") + b"\\x00" + payload,
            hashlib.sha256,
        ).hexdigest()
        envelope = json.dumps(
            {"version": 1, "manifest": payload.decode("utf-8"), "hmac_sha256": mac},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        if len(envelope) > MAX_MANIFEST_BYTES:
            raise SupervisorManifestError("Authenticated manifest exceeds its size limit.")
        return envelope

    @staticmethod
    def _decode_authenticated_payload(
        envelope: bytes, execution_id: str, capability: bytes
    ) -> SupervisorManifest:
        if not isinstance(capability, bytes) or len(capability) != 32:
            raise SupervisorManifestError("Manifest authentication requires a 32-byte execution capability.")
        if not isinstance(envelope, bytes) or len(envelope) > MAX_MANIFEST_BYTES:
            raise SupervisorManifestError("Authenticated manifest is oversized or invalid.")
        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise SupervisorManifestError("Authenticated manifest has duplicate fields.")
                result[key] = value
            return result
        try:
            value = json.loads(envelope.decode("utf-8"), object_pairs_hook=unique_object)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise SupervisorManifestError("Authenticated manifest envelope is malformed.") from exc
        if not isinstance(value, dict) or set(value) != {"version", "manifest", "hmac_sha256"} or type(value["version"]) is not int or value["version"] != 1:
            raise SupervisorManifestError("Authenticated manifest envelope has invalid fields.")
        if not isinstance(value["manifest"], str) or not isinstance(value["hmac_sha256"], str):
            raise SupervisorManifestError("Authenticated manifest envelope fields have invalid types.")
        try:
            payload = value["manifest"].encode("utf-8")
        except UnicodeError as exc:
            raise SupervisorManifestError("Authenticated manifest payload is invalid.") from exc
        expected = hmac.new(
            capability,
            b"frankenstein-supervisor-manifest-v1\\x00"
            + execution_id.encode("ascii") + b"\\x00" + payload,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(value["hmac_sha256"], expected):
            raise SupervisorManifestError("Manifest authentication failed.")
        manifest = SupervisorManifest.from_json(payload)
        if manifest.execution_id != execution_id:
            raise SupervisorManifestError("Manifest execution identity does not match its lookup key.")
        return manifest

    def store(self, manifest: SupervisorManifest, *, capability: bytes) -> str:
        """Persist an authenticated manifest with create-new semantics and verified read-back."""
        if not isinstance(manifest, SupervisorManifest):
            raise TypeError("manifest must be a SupervisorManifest")
        self._verify_directory()
        payload = self._authenticated_payload(manifest, capability)
        name = self._filename(manifest.execution_id)
        access = (
            self._GENERIC_READ | self._GENERIC_WRITE | self._READ_CONTROL
            | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE | 0x00040000
        )
        created = self._adapter.create_file_child(
            self._directory, name, desired_access=access
        )
        try:
            if self._adapter.file_handle_is_reparse_point(created):
                raise SupervisorManifestError("Created manifest file is a reparse point.")
            if not self._adapter.file_handle_is_regular(created):
                raise SupervisorManifestError("Created manifest target is not a regular file.")
            _apply_created_file_dacl(self._adapter, created, self._file_dacl)
            identity = self._adapter.file_handle_identity(created)
            fd = self._adapter.file_handle_open_fd(created, os.O_RDWR)
            try:
                self._write_all(fd, payload)
            finally:
                os.close(fd)
        finally:
            created.close()

        self._verify_directory()
        reopened = self._open_verified(
            name,
            self._GENERIC_READ | self._READ_CONTROL
            | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE,
        )
        try:
            if self._adapter.file_handle_identity(reopened) != identity:
                raise SupervisorManifestError("Manifest file identity changed after creation.")
            fd = self._adapter.file_handle_open_fd(reopened, os.O_RDONLY)
            try:
                actual = self._read_all(fd)
            finally:
                os.close(fd)
            decoded = self._decode_authenticated_payload(actual, manifest.execution_id, capability)
            if actual != payload or decoded != manifest:
                raise SupervisorManifestError("Manifest durable read-back verification failed.")
        finally:
            reopened.close()
        return name

    def load(self, execution_id: str, *, capability: bytes) -> SupervisorManifest:
        """Load, authenticate, and strictly validate one execution manifest."""
        self._verify_directory()
        name = self._filename(execution_id)
        handle = self._open_verified(
            name,
            self._GENERIC_READ | self._READ_CONTROL
            | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE,
        )
        try:
            fd = self._adapter.file_handle_open_fd(handle, os.O_RDONLY)
            try:
                payload = self._read_all(fd)
            finally:
                os.close(fd)
        finally:
            handle.close()
        return self._decode_authenticated_payload(payload, execution_id, capability)


@dataclass(frozen=True, slots=True)
class SupervisorJournalRecord:
    """One immutable, authenticated lifecycle transition."""

    execution_id: str
    sequence: int
    previous_sha256: str
    state: str
    version: int = 1

    def __post_init__(self) -> None:
        _identifier(self.execution_id, "execution_id")
        if type(self.sequence) is not int or self.sequence <= 0:
            raise SupervisorManifestError("Journal sequence must be a positive integer.")
        if not isinstance(self.previous_sha256, str) or not _SHA256_RE.fullmatch(self.previous_sha256):
            raise SupervisorManifestError("Journal previous_sha256 must be a lowercase SHA-256 digest.")
        if self.state not in _STATES:
            raise SupervisorManifestError("Journal state is invalid.")
        if type(self.version) is not int or self.version != 1:
            raise SupervisorManifestError("Unsupported supervisor journal version.")

    def to_json(self) -> bytes:
        return json.dumps(
            {
                "version": self.version,
                "execution_id": self.execution_id,
                "sequence": self.sequence,
                "previous_sha256": self.previous_sha256,
                "state": self.state,
            },
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")

    @classmethod
    def from_json(cls, raw: bytes) -> "SupervisorJournalRecord":
        if not isinstance(raw, bytes) or not raw or len(raw) > 4096:
            raise SupervisorManifestError("Journal record is empty, invalid, or oversized.")
        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise SupervisorManifestError("Journal record contains duplicate fields.")
                result[key] = value
            return result
        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise SupervisorManifestError("Journal record is malformed.") from exc
        expected = {"version", "execution_id", "sequence", "previous_sha256", "state"}
        if not isinstance(value, dict) or set(value) != expected:
            raise SupervisorManifestError("Journal record has missing or unknown fields.")
        return cls(**value)


class WindowsSupervisorJournalStore:
    """Append-only per-transition journal, anchored to a verified root handle.

    Sequence numbers and predecessor digests form a hash chain. Each record is
    a separate create-new file, so a crash cannot overwrite a prior transition.
    verify_through() checks a caller-supplied durable high-water mark; discover()
    enumerates the trusted root handle and verifies all execution-scoped records.
    Callers must still reconcile the discovered tail against durable task state.
    """

    _GENERIC_READ = 0x80000000
    _GENERIC_WRITE = 0x40000000
    _READ_CONTROL = 0x00020000
    _FILE_READ_ATTRIBUTES = 0x00000080
    _SYNCHRONIZE = 0x00100000
    _GENESIS = "0" * 64
    _TRANSITIONS = {
        "starting": frozenset({"running", "uncertain", "terminal"}),
        "running": frozenset({"uncertain", "terminal"}),
        "uncertain": frozenset({"terminal"}),
        "terminal": frozenset(),
    }

    def __init__(
        self, adapter: Any, directory_handle: Any, *,
        expected_directory_identity: Any,
        expected_directory_dacl_sddl: str,
        expected_file_dacl_sddl: str,
    ) -> None:
        if not expected_directory_dacl_sddl or not expected_file_dacl_sddl:
            raise SupervisorManifestError("Journal root and file DACL policies are required.")
        self._adapter = adapter
        self._directory = directory_handle
        self._directory_identity = expected_directory_identity
        self._directory_dacl = expected_directory_dacl_sddl
        self._file_dacl = expected_file_dacl_sddl
        self._verify_directory()

    def _verify_directory(self) -> None:
        if not self._adapter.handle_is_directory(self._directory):
            raise SupervisorManifestError("Journal root is not a directory.")
        if self._adapter.handle_is_reparse_point(self._directory):
            raise SupervisorManifestError("Journal root is a reparse point.")
        if self._adapter.handle_identity(self._directory) != self._directory_identity:
            raise SupervisorManifestError("Journal root identity changed.")
        if not protected_dacl_sddl_matches(
            self._adapter.read_handle_dacl_sddl(self._directory), self._directory_dacl,
        ):
            raise SupervisorManifestError("Journal root DACL changed.")

    @staticmethod
    def _filename(execution_id: str, sequence: int) -> str:
        _identifier(execution_id, "execution_id")
        if type(sequence) is not int or sequence <= 0:
            raise SupervisorManifestError("Journal sequence must be positive.")
        scope = hashlib.sha256(execution_id.encode("ascii")).hexdigest()
        return f"journal-{scope}-{sequence:020d}.json"

    @staticmethod
    def _envelope(record: SupervisorJournalRecord, capability: bytes) -> bytes:
        if not isinstance(capability, bytes) or len(capability) != 32:
            raise SupervisorManifestError("Journal authentication requires a 32-byte execution capability.")
        payload = record.to_json()
        mac = hmac.new(
            capability,
            b"frankenstein-supervisor-journal-v1\x00"
            + record.execution_id.encode("ascii") + b"\x00" + payload,
            hashlib.sha256,
        ).hexdigest()
        encoded = json.dumps(
            {"version": 1, "record": payload.decode("utf-8"), "hmac_sha256": mac},
            sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
        if len(encoded) > 8192:
            raise SupervisorManifestError("Authenticated journal record is oversized.")
        return encoded

    @staticmethod
    def _decode(envelope: bytes, execution_id: str, capability: bytes) -> SupervisorJournalRecord:
        if not isinstance(capability, bytes) or len(capability) != 32:
            raise SupervisorManifestError("Journal authentication requires a 32-byte execution capability.")
        if not isinstance(envelope, bytes) or not envelope or len(envelope) > 8192:
            raise SupervisorManifestError("Authenticated journal envelope is empty or oversized.")
        def unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, value in pairs:
                if key in result:
                    raise SupervisorManifestError("Journal envelope contains duplicate fields.")
                result[key] = value
            return result
        try:
            value = json.loads(envelope.decode("utf-8"), object_pairs_hook=unique_object)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise SupervisorManifestError("Journal envelope is malformed.") from exc
        if (not isinstance(value, dict) or set(value) != {"version", "record", "hmac_sha256"}
                or type(value["version"]) is not int or value["version"] != 1
                or not isinstance(value["record"], str)
                or not isinstance(value["hmac_sha256"], str)):
            raise SupervisorManifestError("Journal envelope fields are invalid.")
        payload = value["record"].encode("utf-8")
        expected = hmac.new(
            capability,
            b"frankenstein-supervisor-journal-v1\x00"
            + execution_id.encode("ascii") + b"\x00" + payload,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(value["hmac_sha256"], expected):
            raise SupervisorManifestError("Journal authentication failed.")
        record = SupervisorJournalRecord.from_json(payload)
        if record.execution_id != execution_id:
            raise SupervisorManifestError("Journal execution identity mismatch.")
        return record

    def _read(self, execution_id: str, sequence: int, capability: bytes) -> tuple[SupervisorJournalRecord, bytes]:
        self._verify_directory()
        name = self._filename(execution_id, sequence)
        handle = self._adapter.open_file_child(
            self._directory, name,
            desired_access=self._GENERIC_READ | self._READ_CONTROL
            | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE,
        )
        try:
            if self._adapter.file_handle_is_reparse_point(handle) or not self._adapter.file_handle_is_regular(handle):
                raise SupervisorManifestError("Journal record is not a regular non-reparse file.")
            if not protected_dacl_sddl_matches(
                self._adapter.read_file_handle_dacl_sddl(handle), self._file_dacl,
            ):
                raise SupervisorManifestError("Journal record DACL does not match policy.")
            fd = self._adapter.file_handle_open_fd(handle, os.O_RDONLY)
            try:
                chunks = []
                remaining = 8193
                while remaining:
                    chunk = os.read(fd, min(remaining, 4096))
                    if not chunk:
                        break
                    chunks.append(chunk)
                    remaining -= len(chunk)
                envelope = b"".join(chunks)
            finally:
                os.close(fd)
        finally:
            handle.close()
        record = self._decode(envelope, execution_id, capability)
        if record.sequence != sequence:
            raise SupervisorManifestError("Journal filename and sequence disagree.")
        return record, envelope

    def append(
        self, execution_id: str, *, sequence: int, state: str,
        capability: bytes,
    ) -> str:
        """Create exactly the next authenticated transition; never overwrite."""
        if type(sequence) is not int or sequence <= 0:
            raise SupervisorManifestError("Journal sequence must be positive.")
        if sequence == 1:
            previous_digest = self._GENESIS
            previous_state = None
            if state != "starting":
                raise SupervisorManifestError("The first journal transition must be starting.")
        else:
            # Never extend a locally plausible tail while an earlier link is
            # missing or corrupt. Validate the complete authenticated prefix
            # before deriving the next transition.
            verified_prefix = self.verify_through(
                execution_id, sequence=sequence - 1, capability=capability,
            )
            previous, previous_envelope = self._read(execution_id, sequence - 1, capability)
            if not verified_prefix or verified_prefix[-1] != previous:
                raise SupervisorManifestError("Journal predecessor changed during append.")
            previous_digest = hashlib.sha256(previous_envelope).hexdigest()
            previous_state = previous.state
            if state not in self._TRANSITIONS[previous_state]:
                raise SupervisorManifestError("Journal lifecycle transition is not permitted.")
        record = SupervisorJournalRecord(
            execution_id=execution_id, sequence=sequence,
            previous_sha256=previous_digest, state=state,
        )
        envelope = self._envelope(record, capability)
        self._verify_directory()
        name = self._filename(execution_id, sequence)
        access = (
            self._GENERIC_READ | self._GENERIC_WRITE | self._READ_CONTROL
            | self._FILE_READ_ATTRIBUTES | self._SYNCHRONIZE | 0x00040000
        )
        created = self._adapter.create_file_child(
            self._directory, name, desired_access=access
        )
        try:
            if self._adapter.file_handle_is_reparse_point(created) or not self._adapter.file_handle_is_regular(created):
                raise SupervisorManifestError("Created journal target is not a regular non-reparse file.")
            _apply_created_file_dacl(self._adapter, created, self._file_dacl)
            identity = self._adapter.file_handle_identity(created)
            fd = self._adapter.file_handle_open_fd(created, os.O_RDWR)
            try:
                WindowsSupervisorManifestStore._write_all(fd, envelope)
            finally:
                os.close(fd)
        finally:
            created.close()
        verified, actual = self._read(execution_id, sequence, capability)
        if actual != envelope or verified != record:
            raise SupervisorManifestError("Journal record durable read-back verification failed.")
        return name

    def verify_through(
        self, execution_id: str, *, sequence: int, capability: bytes,
    ) -> tuple[SupervisorJournalRecord, ...]:
        """Verify a contiguous chain through a caller-supplied durable high-water mark."""
        if type(sequence) is not int or sequence < 0:
            raise SupervisorManifestError("Journal recovery high-water mark must be non-negative.")
        records = []
        previous_digest = self._GENESIS
        previous_state = None
        for current in range(1, sequence + 1):
            record, envelope = self._read(execution_id, current, capability)
            if record.previous_sha256 != previous_digest:
                raise SupervisorManifestError("Journal hash chain has a gap or predecessor mismatch.")
            if current == 1:
                if record.state != "starting":
                    raise SupervisorManifestError("Journal does not begin in starting state.")
            elif record.state not in self._TRANSITIONS[previous_state]:
                raise SupervisorManifestError("Journal contains an invalid lifecycle transition.")
            records.append(record)
            previous_digest = hashlib.sha256(envelope).hexdigest()
            previous_state = record.state
        return tuple(records)

    def record_digest(
        self, execution_id: str, *, sequence: int, capability: bytes,
    ) -> str:
        """Return the envelope digest for one record after authenticating its full prefix.

        This is the stable predecessor/ledger digest, not the digest of the
        JSON payload alone. Re-verifying the prefix prevents callers from
        obtaining a digest for a terminal-looking record behind a broken chain.
        """
        if type(sequence) is not int or sequence <= 0:
            raise SupervisorManifestError("Journal sequence must be positive.")
        records = self.verify_through(
            execution_id, sequence=sequence, capability=capability,
        )
        if len(records) != sequence or records[-1].sequence != sequence:
            raise SupervisorManifestError("Journal record could not be verified.")
        record, envelope = self._read(execution_id, sequence, capability)
        if record != records[-1]:
            raise SupervisorManifestError("Journal record changed during digest verification.")
        return hashlib.sha256(envelope).hexdigest()

    def discover(self, execution_id: str, *, capability: bytes) -> tuple[SupervisorJournalRecord, ...]:
        """Discover and verify every journal record for one execution by handle enumeration.

        The scan is limited to the execution's hashed filename prefix. Any malformed
        suffix, duplicate sequence, missing sequence, partial file, or invalid chain
        fails closed. A valid discovered tail still requires reconciliation against
        durable task/attempt state by the caller.
        """
        _identifier(execution_id, "execution_id")
        try:
            self._verify_directory()
        except Exception as exc:
            raise SupervisorJournalDiscoveryError(
                "journal_directory_verify_failed",
            ) from exc
        prefix = "journal-" + hashlib.sha256(execution_id.encode("ascii")).hexdigest() + "-"
        suffix = ".json"
        try:
            names = self._adapter.enumerate_child_names(self._directory)
        except Exception as exc:
            raise SupervisorJournalDiscoveryError(
                "journal_enumeration_failed",
            ) from exc
        sequences: list[int] = []
        for name in names:
            if not name.startswith(prefix):
                continue
            tail = name[len(prefix):]
            if not tail.endswith(suffix):
                raise SupervisorManifestError("Journal directory contains a malformed execution record name.")
            number = tail[:-len(suffix)]
            if len(number) != 20 or not number.isascii() or not number.isdigit():
                raise SupervisorManifestError("Journal directory contains an invalid sequence filename.")
            sequence = int(number)
            if sequence <= 0:
                raise SupervisorManifestError("Journal directory contains a non-positive sequence.")
            sequences.append(sequence)
        if len(sequences) != len(set(sequences)):
            raise SupervisorManifestError("Journal directory contains duplicate sequence numbers.")
        if not sequences:
            return ()
        high_water = max(sequences)
        if high_water > 100000:
            raise SupervisorManifestError("Journal discovery exceeded its sequence safety limit.")
        if set(sequences) != set(range(1, high_water + 1)):
            raise SupervisorManifestError("Journal discovery found a missing sequence.")
        try:
            return self.verify_through(execution_id, sequence=high_water, capability=capability)
        except Exception as exc:
            raise SupervisorJournalDiscoveryError(
                "journal_record_verification_failed",
            ) from exc
