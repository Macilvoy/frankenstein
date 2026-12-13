from __future__ import annotations

import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator


class CredentialStateError(RuntimeError):
    """Credential lifecycle state is invalid or unavailable."""


def _secure_windows_acl(path: Path, *, is_directory: bool) -> None:
    """Apply a protected Windows DACL granting access only to SYSTEM and owner."""
    if os.name != "nt":
        return

    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    )
    convert.restype = wintypes.BOOL

    set_security = advapi32.SetFileSecurityW
    set_security.argtypes = (
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_void_p,
    )
    set_security.restype = wintypes.BOOL

    local_free = kernel32.LocalFree
    local_free.argtypes = (ctypes.c_void_p,)
    local_free.restype = ctypes.c_void_p

    inheritance = "OICI" if is_directory else ""
    sddl = f"D:P(A;{inheritance};FA;;;SY)(A;{inheritance};FA;;;OW)"

    descriptor = ctypes.c_void_p()
    if not convert(sddl, 1, ctypes.byref(descriptor), None):
        raise CredentialStateError(
            "Windows credential storage security could not be initialized."
        )

    try:
        # DACL_SECURITY_INFORMATION | PROTECTED_DACL_SECURITY_INFORMATION
        flags = 0x00000004 | 0x80000000
        if not set_security(str(path), flags, descriptor):
            raise CredentialStateError(
                "Windows credential storage permissions could not be secured."
            )
    finally:
        local_free(descriptor)


def _timestamp(value: datetime | None = None) -> str:
    value = value or datetime.now(timezone.utc)
    if value.tzinfo is None or value.utcoffset() is None:
        raise CredentialStateError("Lifecycle timestamps must be timezone-aware.")
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class CredentialIdentity:
    """Scope-qualified identity; never contains a provider secret."""

    scope: str
    credential_id: str
    owner_id: str | None = None

    def __post_init__(self) -> None:
        if self.scope not in {"user-global", "project", "task", "session"}:
            raise CredentialStateError("Unsupported credential identity scope.")
        if not isinstance(self.credential_id, str) or not self.credential_id:
            raise CredentialStateError("Invalid logical credential ID.")

        if self.scope == "user-global":
            if self.owner_id is not None:
                raise CredentialStateError("User-global identity cannot have an owner.")
        elif not isinstance(self.owner_id, str) or not self.owner_id.strip():
            raise CredentialStateError("Scoped credential identity requires an owner.")

    def to_document(self) -> dict:
        return {
            "scope": self.scope,
            "owner_id": self.owner_id,
            "credential_id": self.credential_id,
        }


@dataclass(frozen=True, slots=True)
class CredentialLifecycleRecord:
    """Persistent operational state for one logical credential identity."""

    identity: CredentialIdentity
    status: str = "active"
    revision: int = 1
    updated_at: str = ""
    last_rotated_at: str | None = None
    last_operation: str = "created"

    def __post_init__(self) -> None:
        if not isinstance(self.identity, CredentialIdentity):
            raise CredentialStateError("Invalid lifecycle identity.")
        if self.status not in {"active", "revoked"}:
            raise CredentialStateError("Invalid credential lifecycle status.")
        if isinstance(self.revision, bool) or not isinstance(self.revision, int) or self.revision < 1:
            raise CredentialStateError("Invalid lifecycle revision.")
        valid_pairs = {
            ("active", "created"),
            ("active", "rotated"),
            ("revoked", "revoked"),
            ("active", "restored"),
        }
        if self.last_operation not in {"created", "rotated", "revoked", "restored"}:
            raise CredentialStateError("Invalid lifecycle operation.")
        if (self.status, self.last_operation) not in valid_pairs:
            raise CredentialStateError(
                "Lifecycle status does not match its recorded operation."
            )
        if not self.updated_at:
            object.__setattr__(self, "updated_at", _timestamp())
        _parse_timestamp(self.updated_at)
        if self.last_rotated_at is not None:
            _parse_timestamp(self.last_rotated_at)

    def to_document(self) -> dict:
        return {
            "identity": self.identity.to_document(),
            "status": self.status,
            "revision": self.revision,
            "updated_at": self.updated_at,
            "last_rotated_at": self.last_rotated_at,
            "last_operation": self.last_operation,
        }


def _parse_timestamp(value: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise CredentialStateError("Invalid lifecycle timestamp.")
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        raise CredentialStateError("Invalid lifecycle timestamp.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CredentialStateError("Lifecycle timestamp must include a timezone.")
    return parsed.astimezone(timezone.utc)


def _identity_from_document(data: object) -> CredentialIdentity:
    if not isinstance(data, dict) or set(data) != {
        "scope", "owner_id", "credential_id"
    }:
        raise CredentialStateError("Invalid lifecycle identity record.")
    return CredentialIdentity(
        scope=data["scope"],
        owner_id=data["owner_id"],
        credential_id=data["credential_id"],
    )


def _record_from_document(data: object) -> CredentialLifecycleRecord:
    required = {
        "identity", "status", "revision", "updated_at",
        "last_rotated_at", "last_operation",
    }
    if not isinstance(data, dict) or set(data) != required:
        raise CredentialStateError("Invalid lifecycle record.")
    return CredentialLifecycleRecord(
        identity=_identity_from_document(data["identity"]),
        status=data["status"],
        revision=data["revision"],
        updated_at=data["updated_at"],
        last_rotated_at=data["last_rotated_at"],
        last_operation=data["last_operation"],
    )


class CredentialLifecycleStorage:
    """Locked, atomic lifecycle state storage; never stores secret values.

    Each instance is bound to one storage directory and one permitted scope.
    Corrupt state is never silently replaced or restored from an older backup.
    """

    SCHEMA_VERSION = 1

    def __init__(
        self,
        directory: str | Path,
        *,
        permitted_scope: str,
        owner_id: str | None = None,
    ) -> None:
        if permitted_scope not in {"user-global", "project"}:
            raise CredentialStateError(
                "Persistent lifecycle storage supports user-global and project scopes only."
            )
        if permitted_scope == "user-global" and owner_id is not None:
            raise CredentialStateError("User-global storage cannot have an owner.")
        if permitted_scope == "project" and (
            not isinstance(owner_id, str) or not owner_id.strip()
        ):
            raise CredentialStateError("Project storage requires a project ID.")

        self.directory = Path(directory).expanduser()
        self.path = self.directory / "lifecycle.json"
        self.lock_path = self.directory / "lifecycle.lock"
        self.transaction_lock_path = self.directory / "lifecycle.transaction.lock"
        self.permitted_scope = permitted_scope
        self.owner_id = owner_id

    def _validate_identity(self, identity: CredentialIdentity) -> None:
        if not isinstance(identity, CredentialIdentity):
            raise CredentialStateError("Invalid lifecycle identity.")
        if identity.scope != self.permitted_scope:
            raise CredentialStateError("Credential identity belongs to another scope.")
        if identity.owner_id != self.owner_id:
            raise CredentialStateError("Credential identity belongs to another owner.")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self.directory.mkdir(parents=True, exist_ok=True)
        try:
            if self.directory.is_symlink():
                raise CredentialStateError("Credential state directory cannot be a symlink.")
            if os.name == "nt":
                _secure_windows_acl(self.directory, is_directory=True)
            else:
                self.directory.chmod(0o700)

            if self.lock_path.is_symlink():
                raise CredentialStateError("Credential state lock cannot be a symlink.")

            with self.lock_path.open("a+b") as lock_file:
                if os.name == "nt":
                    _secure_windows_acl(self.lock_path, is_directory=False)
                    import msvcrt
                    lock_file.seek(0, os.SEEK_END)
                    if lock_file.tell() == 0:
                        lock_file.write(b"\\0")
                        lock_file.flush()
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                    try:
                        yield
                    finally:
                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    os.chmod(self.lock_path, 0o600)
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except CredentialStateError:
            raise
        except Exception:
            raise CredentialStateError("Credential lifecycle storage is unavailable.") from None


    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Serialize complete lifecycle operations across processes."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            lock_path = self.transaction_lock_path

            if self.directory.is_symlink() or lock_path.is_symlink():
                raise CredentialStateError(
                    "Credential transaction lock path is unsafe."
                )

            if os.name == "nt":
                _secure_windows_acl(self.directory, is_directory=True)
            else:
                self.directory.chmod(0o700)

            lock_file = lock_path.open("a+b")
        except CredentialStateError:
            raise
        except Exception:
            raise CredentialStateError(
                "Credential lifecycle transaction is unavailable."
            ) from None

        with lock_file:
            acquired = False
            try:
                if os.name == "nt":
                    _secure_windows_acl(lock_path, is_directory=False)
                    import msvcrt

                    lock_file.seek(0, os.SEEK_END)
                    if lock_file.tell() == 0:
                        lock_file.write(b"\\0")
                        lock_file.flush()
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                else:
                    import fcntl

                    os.chmod(lock_path, 0o600)
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)

                acquired = True
            except Exception:
                raise CredentialStateError(
                    "Credential lifecycle transaction lock could not be acquired."
                ) from None

            try:
                # Do not catch exceptions from the protected operation.
                yield
            finally:
                if acquired:
                    try:
                        if os.name == "nt":
                            import msvcrt

                            lock_file.seek(0)
                            msvcrt.locking(
                                lock_file.fileno(), msvcrt.LK_UNLCK, 1
                            )
                        else:
                            import fcntl

                            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                    except Exception:
                        raise CredentialStateError(
                            "Credential lifecycle transaction lock could not be released."
                        ) from None

    @staticmethod
    def _reject_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key.")
            result[key] = value
        return result

    def _load_unlocked(self) -> dict[CredentialIdentity, CredentialLifecycleRecord]:
        if not self.path.exists():
            return {}
        if self.path.is_symlink():
            raise CredentialStateError("Credential state file cannot be a symlink.")
        if os.name == "nt":
            _secure_windows_acl(self.path, is_directory=False)
        try:
            raw = self.path.read_bytes()
            document = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=self._reject_duplicate_keys,
            )
        except Exception:
            raise CredentialStateError(
                "Credential lifecycle state is corrupt or unreadable; refusing access."
            ) from None

        if (
            not isinstance(document, dict)
            or set(document) != {"schema_version", "records"}
            or document["schema_version"] != self.SCHEMA_VERSION
            or not isinstance(document["records"], list)
        ):
            raise CredentialStateError("Unsupported credential lifecycle state format.")

        records = {}
        for item in document["records"]:
            record = _record_from_document(item)
            self._validate_identity(record.identity)
            if record.identity in records:
                raise CredentialStateError("Duplicate credential lifecycle identity.")
            records[record.identity] = record
        return records

    def _write_unlocked(
        self,
        records: dict[CredentialIdentity, CredentialLifecycleRecord],
    ) -> None:
        document = {
            "schema_version": self.SCHEMA_VERSION,
            "records": [
                records[key].to_document()
                for key in sorted(
                    records,
                    key=lambda item: (
                        item.scope, item.owner_id or "", item.credential_id
                    ),
                )
            ],
        }
        content = (
            json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        ).encode("utf-8")

        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.directory,
                prefix=".lifecycle.",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                if os.name == "nt":
                    _secure_windows_acl(temporary, is_directory=False)
                else:
                    os.chmod(temporary, 0o600)
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
            if os.name != "nt":
                directory_fd = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except Exception:
            raise CredentialStateError(
                "Credential lifecycle state could not be persisted."
            ) from None
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    pass

    def load(self) -> tuple[CredentialLifecycleRecord, ...]:
        with self._locked():
            records = self._load_unlocked()
            return tuple(records.values())

    def get(self, identity: CredentialIdentity) -> CredentialLifecycleRecord | None:
        self._validate_identity(identity)
        with self._locked():
            return self._load_unlocked().get(identity)

    def update(
        self,
        identity: CredentialIdentity,
        *,
        status: str,
        operation: str,
        rotated_at: str | None = None,
    ) -> CredentialLifecycleRecord:
        self._validate_identity(identity)
        if status not in {"active", "revoked"}:
            raise CredentialStateError("Invalid lifecycle status.")
        if operation not in {"created", "rotated", "revoked", "restored"}:
            raise CredentialStateError("Invalid lifecycle operation.")

        expected_status = {
            "created": "active",
            "rotated": "active",
            "revoked": "revoked",
            "restored": "active",
        }[operation]
        if status != expected_status:
            raise CredentialStateError(
                "Lifecycle status does not match the requested operation."
            )

        if rotated_at is not None:
            _parse_timestamp(rotated_at)
        if operation == "rotated" and rotated_at is None:
            raise CredentialStateError("Rotation requires a rotation timestamp.")
        if operation != "rotated" and rotated_at is not None:
            raise CredentialStateError(
                "Rotation timestamp is only valid for rotation."
            )

        with self._locked():
            records = self._load_unlocked()
            previous = records.get(identity)

            if operation == "created" and previous is not None:
                raise CredentialStateError(
                    "Credential lifecycle record already exists."
                )
            if operation == "restored" and (
                previous is None or previous.status != "revoked"
            ):
                raise CredentialStateError(
                    "Only a revoked credential can be restored."
                )
            if operation == "revoked" and (
                previous is None or previous.status != "active"
            ):
                raise CredentialStateError(
                    "Only an active credential can be revoked."
                )
            if operation == "rotated" and (
                previous is None or previous.status != "revoked"
            ):
                raise CredentialStateError(
                    "Rotation requires a previously revoked credential."
                )

            now = _timestamp()
            record = CredentialLifecycleRecord(
                identity=identity,
                status=status,
                revision=(previous.revision + 1 if previous else 1),
                updated_at=now,
                last_rotated_at=(
                    rotated_at
                    if rotated_at is not None
                    else previous.last_rotated_at if previous else None
                ),
                last_operation=operation,
            )
            records[identity] = record
            self._write_unlocked(records)
            return record

    def delete_reference_state(self, identity: CredentialIdentity) -> bool:
        """Remove lifecycle metadata only; never touches the provider entry."""
        self._validate_identity(identity)
        with self._locked():
            records = self._load_unlocked()
            if identity not in records:
                return False
            del records[identity]
            self._write_unlocked(records)
            return True
