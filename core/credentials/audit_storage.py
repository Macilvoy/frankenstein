"""Append-only, hash-chained credential audit storage."""

from __future__ import annotations

import hashlib
import json
import os
import uuid
from datetime import datetime, timezone
from dataclasses import dataclass

from core.credentials.archive import create_archive_segment_metadata
from core.credentials.archive_transaction import (
    CredentialAuditArchiveTransaction,
    CredentialAuditArchiveTransactionError,
)
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from core.credentials.audit import (
    CredentialAuditError,
    CredentialAuditEvent,
    create_audit_event,
)
from core.credentials.archive_index import (
    CredentialAuditArchiveIndex,
    CredentialAuditArchiveIndexError,
)
from core.credentials.state import (
    CredentialStateError,
    _secure_windows_acl,
)


@dataclass(frozen=True)
class CredentialOperationStatus:
    start_event_id: str
    credential_id: str
    operation: str
    status: str
    terminal_event_ids: tuple[str, ...]


class CredentialAuditStorageError(RuntimeError):
    """Credential audit storage is unsafe, corrupt, or unavailable."""


class CredentialAuditStorage:
    """One-scope append-only JSONL audit log."""

    def __init__(self, directory: str | Path, *, scope: str, owner_id: str | None = None):
        if scope not in {"user-global", "project"}:
            raise CredentialAuditStorageError("Unsupported audit storage scope.")
        if scope == "user-global" and owner_id is not None:
            raise CredentialAuditStorageError("Global audit storage cannot have an owner.")
        if scope == "project" and (
            not isinstance(owner_id, str) or not owner_id.strip()
        ):
            raise CredentialAuditStorageError("Project audit storage requires an owner.")

        self.directory = Path(directory).expanduser()
        self.path = self.directory / "events.jsonl"
        self.lock_path = self.directory / "audit.lock"
        self.archive_directory = self.directory / "archive"
        self.archive_index_path = self.archive_directory / "index.jsonl"
        self.scope = scope
        self.owner_id = owner_id

    @contextmanager
    def _locked(self) -> Iterator[None]:
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            if self.directory.is_symlink():
                raise CredentialAuditStorageError("Audit directory cannot be a symlink.")

            if os.name == "nt":
                _secure_windows_acl(self.directory, is_directory=True)
            else:
                self.directory.chmod(0o700)

            if self.lock_path.is_symlink():
                raise CredentialAuditStorageError("Audit lock cannot be a symlink.")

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

        except CredentialAuditStorageError:
            raise
        except Exception:
            raise CredentialAuditStorageError("Audit storage is unavailable.") from None

    @staticmethod
    def _parse_line(raw: bytes) -> dict:
        def reject_duplicates(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate JSON key.")
                result[key] = value
            return result

        try:
            data = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=reject_duplicates,
            )
        except Exception:
            raise CredentialAuditStorageError(
                "Audit log contains malformed JSON."
            ) from None

        if not isinstance(data, dict):
            raise CredentialAuditStorageError("Audit log record is not an object.")

        return data

    def _verify_log_bytes(
        self,
        raw: bytes,
        *,
        previous_hash: str | None = None,
    ) -> tuple[CredentialAuditEvent, ...]:
        if not isinstance(raw, bytes):
            raise CredentialAuditStorageError("Audit log content must be bytes.")
        if not raw:
            return ()
        if not raw.endswith(b"\n"):
            raise CredentialAuditStorageError(
                "Audit log has an incomplete trailing record."
            )

        events = []
        chain_hash = previous_hash

        for line_number, line in enumerate(raw.splitlines(), start=1):
            if not line:
                raise CredentialAuditStorageError(
                    f"Audit log contains an empty record at line {line_number}."
                )

            data = self._parse_line(line)
            try:
                event = CredentialAuditEvent(**{
                    key: value
                    for key, value in data.items()
                    if key != "schema_version"
                })
                if set(data) != set(event.to_dict()) | {"schema_version"}:
                    raise CredentialAuditStorageError(
                        "Audit event contains unknown or missing fields."
                    )
                if data["schema_version"] != 1:
                    raise CredentialAuditStorageError(
                        "Unsupported audit event schema version."
                    )

                if event.previous_hash != chain_hash:
                    raise CredentialAuditStorageError(
                        f"Audit hash chain is broken at line {line_number}."
                    )

                expected_hash = hashlib.sha256(event.canonical_bytes()).hexdigest()
                if event.event_hash != expected_hash:
                    raise CredentialAuditStorageError(
                        f"Audit event hash mismatch at line {line_number}."
                    )

                if event.scope != self.scope or event.owner_id != self.owner_id:
                    raise CredentialAuditStorageError(
                        f"Audit scope mismatch at line {line_number}."
                    )
            except CredentialAuditStorageError:
                raise
            except Exception:
                raise CredentialAuditStorageError(
                    f"Invalid audit event at line {line_number}."
                ) from None

            events.append(event)
            chain_hash = event.event_hash

        return tuple(events)

    def _read_verified_unlocked(
        self,
        *,
        previous_hash: str | None = None,
    ) -> tuple[CredentialAuditEvent, ...]:
        if not self.path.exists():
            return ()
        if self.path.is_symlink():
            raise CredentialAuditStorageError("Audit log cannot be a symlink.")

        if os.name == "nt":
            _secure_windows_acl(self.path, is_directory=False)
        else:
            os.chmod(self.path, 0o600)

        try:
            raw = self.path.read_bytes()
        except OSError:
            raise CredentialAuditStorageError("Audit log cannot be read.") from None

        return self._verify_log_bytes(raw, previous_hash=previous_hash)

    def _read_archive_verified_unlocked(self) -> tuple[CredentialAuditEvent, ...]:
        archive_dir = self.archive_directory

        if not archive_dir.exists():
            return ()
        if archive_dir.is_symlink():
            raise CredentialAuditStorageError("Audit archive directory cannot be a symlink.")

        if os.name == "nt":
            _secure_windows_acl(archive_dir, is_directory=True)
        else:
            os.chmod(archive_dir, 0o700)

        if not self.archive_index_path.exists():
            unexpected = tuple(archive_dir.iterdir())
            if unexpected:
                raise CredentialAuditStorageError(
                    "Audit archive exists without an index."
                )
            return ()

        if self.archive_index_path.is_symlink():
            raise CredentialAuditStorageError("Audit archive index cannot be a symlink.")

        try:
            if os.name == "nt":
                _secure_windows_acl(self.archive_index_path, is_directory=False)
            else:
                os.chmod(self.archive_index_path, 0o600)

            raw_index = self.archive_index_path.read_bytes()
            index = CredentialAuditArchiveIndex.from_jsonl(
                raw_index,
                scope=self.scope,
                owner_id=self.owner_id,
            )
        except CredentialAuditArchiveIndexError:
            raise CredentialAuditStorageError(
                "Audit archive index failed integrity verification."
            ) from None
        except CredentialAuditStorageError:
            raise
        except Exception:
            raise CredentialAuditStorageError(
                "Audit archive index is unavailable."
            ) from None

        expected_files = {"index.jsonl"} | {
            f"segment-{metadata.sequence:06d}.jsonl"
            for metadata in index.segments
        }
        try:
            for entry in archive_dir.iterdir():
                if entry.is_symlink():
                    raise CredentialAuditStorageError(
                        "Audit archive contains a symlink."
                    )
                if not entry.is_file() or entry.name not in expected_files:
                    raise CredentialAuditStorageError(
                        "Audit archive contains an unexpected entry."
                    )
        except CredentialAuditStorageError:
            raise
        except Exception:
            raise CredentialAuditStorageError(
                "Audit archive directory cannot be inspected."
            ) from None

        archived_events = []

        for metadata in index.segments:
            segment_path = archive_dir / f"segment-{metadata.sequence:06d}.jsonl"

            if segment_path.is_symlink():
                raise CredentialAuditStorageError(
                    "Audit archive segment cannot be a symlink."
                )
            if not segment_path.is_file():
                raise CredentialAuditStorageError(
                    "Audit archive segment is missing."
                )

            try:
                if os.name == "nt":
                    _secure_windows_acl(segment_path, is_directory=False)
                else:
                    os.chmod(segment_path, 0o600)
                segment_bytes = segment_path.read_bytes()
            except Exception:
                raise CredentialAuditStorageError(
                    "Audit archive segment cannot be read."
                ) from None

            digest = hashlib.sha256(segment_bytes).hexdigest()
            if digest != metadata.segment_sha256:
                raise CredentialAuditStorageError(
                    "Audit archive segment digest mismatch."
                )

            events = self._verify_log_bytes(
                segment_bytes,
                previous_hash=metadata.predecessor_event_hash,
            )

            if (
                len(events) != metadata.event_count
                or not events
                or events[0].event_id != metadata.first_event_id
                or events[-1].event_id != metadata.last_event_id
                or events[0].event_hash != metadata.first_event_hash
                or events[-1].event_hash != metadata.last_event_hash
                or events[0].timestamp != metadata.first_event_timestamp
                or events[-1].timestamp != metadata.last_event_timestamp
            ):
                raise CredentialAuditStorageError(
                    "Audit archive segment metadata does not match its events."
                )

            archived_events.extend(events)

        return tuple(archived_events)


    @staticmethod
    def _digest(raw: bytes) -> str:
        return hashlib.sha256(raw).hexdigest()

    def _fsync_directory(self, directory: Path) -> None:
        if os.name == "nt":
            return
        descriptor = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def _atomic_write(self, path: Path, raw: bytes) -> None:
        if path.is_symlink():
            raise CredentialAuditStorageError("Audit transaction path cannot be a symlink.")
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        descriptor = None
        try:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(temporary, flags, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                if stream.write(raw) != len(raw):
                    raise OSError("Incomplete transaction write.")
                stream.flush()
                os.fsync(stream.fileno())
            if os.name == "nt":
                _secure_windows_acl(temporary, is_directory=False)
            else:
                os.chmod(temporary, 0o600)
            os.replace(temporary, path)
            self._fsync_directory(path.parent)
        except Exception:
            if descriptor is not None:
                os.close(descriptor)
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    def _transaction_path(self) -> Path:
        return self.directory / "archive-transaction.json"

    def _transaction_artifact(self, filename: str) -> Path:
        path = self.directory / filename
        if path.parent.resolve() != self.directory.resolve():
            raise CredentialAuditStorageError("Unsafe transaction artifact path.")
        return path

    def _write_transaction(self, transaction) -> None:
        self._atomic_write(
            self._transaction_path(),
            transaction.to_json().encode("utf-8") + b"\n",
        )

    def _advance_transaction(self, transaction, stage: str):
        values = transaction.payload()
        values.pop("schema_version")
        return CredentialAuditArchiveTransaction.create(
            **{**values, "stage": stage}
        )

    def _read_transaction(self):
        path = self._transaction_path()
        if not path.exists():
            return None
        if path.is_symlink():
            raise CredentialAuditStorageError("Audit transaction journal cannot be a symlink.")
        try:
            raw = path.read_bytes()
            if not raw.endswith(b"\n"):
                raise ValueError("Incomplete journal.")
            transaction = CredentialAuditArchiveTransaction.from_json(raw[:-1])
        except Exception:
            raise CredentialAuditStorageError(
                "Audit archive transaction journal is corrupt."
            ) from None
        if transaction.scope != self.scope or transaction.owner_id != self.owner_id:
            raise CredentialAuditStorageError(
                "Audit archive transaction scope mismatch."
            )
        return transaction

    @staticmethod
    def _file_digest(path: Path):
        if not path.exists():
            return None
        if path.is_symlink() or not path.is_file():
            raise CredentialAuditStorageError("Audit transaction artifact is unsafe.")
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def _restore_old_file(
        self,
        target: Path,
        *,
        existed: bool,
        old_digest: str | None,
        backup_name: str,
        new_digest: str,
    ) -> None:
        current_digest = self._file_digest(target)
        if current_digest not in {old_digest, new_digest, None}:
            raise CredentialAuditStorageError(
                "Audit transaction encountered an unexpected file state."
            )
        if existed:
            backup = self._transaction_artifact(backup_name)
            if self._file_digest(backup) != old_digest:
                raise CredentialAuditStorageError(
                    "Audit transaction backup is missing or corrupt."
                )
            self._atomic_write(target, backup.read_bytes())
        elif current_digest == new_digest:
            target.unlink()
            self._fsync_directory(target.parent)

    def _cleanup_transaction(self, transaction) -> None:
        names = (
            transaction.staged_active_filename,
            transaction.staged_index_filename,
            transaction.backup_active_filename,
            transaction.backup_index_filename,
        )
        for name in names:
            artifact = self._transaction_artifact(name)
            if artifact.is_symlink():
                raise CredentialAuditStorageError(
                    "Audit transaction cleanup encountered a symlink."
                )
            artifact.unlink(missing_ok=True)
        self._transaction_path().unlink(missing_ok=True)
        self._fsync_directory(self.directory)

    def _verify_combined_unlocked(self):
        archived = self._read_archive_verified_unlocked()
        checkpoint = archived[-1].event_hash if archived else None
        active = self._read_verified_unlocked(previous_hash=checkpoint)
        return archived, active

    def _recover_transaction_unlocked(self) -> None:
        transaction = self._read_transaction()
        if transaction is None:
            return

        if transaction.stage == "committed":
            archived, active = self._verify_combined_unlocked()
            if (
                self._file_digest(self.path) != transaction.new_active_sha256
                or self._file_digest(self.archive_index_path)
                != transaction.new_index_sha256
            ):
                raise CredentialAuditStorageError(
                    "Committed archive transaction does not match its journal."
                )
            self._cleanup_transaction(transaction)
            return

        segment_path = self.archive_directory / transaction.segment_filename
        segment_valid = (
            self._file_digest(segment_path) == transaction.segment_sha256
        )

        staged_active = self._transaction_artifact(
            transaction.staged_active_filename
        )
        staged_index = self._transaction_artifact(
            transaction.staged_index_filename
        )

        staged_valid = (
            self._file_digest(staged_active) == transaction.new_active_sha256
            and self._file_digest(staged_index) == transaction.new_index_sha256
            and segment_valid
        )

        if staged_valid:
            self.archive_directory.mkdir(parents=True, exist_ok=True)
            if self.archive_directory.is_symlink():
                raise CredentialAuditStorageError(
                    "Audit archive directory cannot be a symlink."
                )

            current_index = self._file_digest(self.archive_index_path)
            if current_index not in {
                transaction.old_index_sha256,
                transaction.new_index_sha256,
                None,
            }:
                raise CredentialAuditStorageError(
                    "Archive index has an unexpected transaction state."
                )

            current_active = self._file_digest(self.path)
            if current_active not in {
                transaction.old_active_sha256,
                transaction.new_active_sha256,
                None,
            }:
                raise CredentialAuditStorageError(
                    "Active audit log has an unexpected transaction state."
                )

            if current_index != transaction.new_index_sha256:
                self._atomic_write(
                    self.archive_index_path,
                    staged_index.read_bytes(),
                )
            transaction = self._advance_transaction(
                transaction, "index_replaced"
            )
            self._write_transaction(transaction)

            if current_active != transaction.new_active_sha256:
                self._atomic_write(self.path, staged_active.read_bytes())
            transaction = self._advance_transaction(
                transaction, "active_replaced"
            )
            self._write_transaction(transaction)

            self._verify_combined_unlocked()
            transaction = self._advance_transaction(transaction, "committed")
            self._write_transaction(transaction)
            self._cleanup_transaction(transaction)
            return

        # Roll back only when both authoritative files are provably old/new
        # and every original file that existed has a verified backup.
        self._restore_old_file(
            self.path,
            existed=transaction.old_active_exists,
            old_digest=transaction.old_active_sha256,
            backup_name=transaction.backup_active_filename,
            new_digest=transaction.new_active_sha256,
        )
        self._restore_old_file(
            self.archive_index_path,
            existed=transaction.old_index_exists,
            old_digest=transaction.old_index_sha256,
            backup_name=transaction.backup_index_filename,
            new_digest=transaction.new_index_sha256,
        )

        # Prove both authoritative files have been restored exactly.
        if (
            self._file_digest(self.path) != transaction.old_active_sha256
            or self._file_digest(self.archive_index_path)
            != transaction.old_index_sha256
        ):
            raise CredentialAuditStorageError(
                "Audit transaction rollback could not be verified."
            )

        # Remove only the segment belonging to this validated journal.
        if segment_path.exists() or segment_path.is_symlink():
            if segment_path.is_symlink():
                raise CredentialAuditStorageError(
                    "Transaction archive segment cannot be a symlink."
                )
            if self._file_digest(segment_path) != transaction.segment_sha256:
                raise CredentialAuditStorageError(
                    "Transaction archive segment changed during rollback."
                )
            segment_path.unlink()
            self._fsync_directory(self.archive_directory)

        self._verify_combined_unlocked()
        self._cleanup_transaction(transaction)

    def archive_before(self, cutoff: datetime) -> tuple[CredentialAuditEvent, ...]:
        """Archive the oldest complete event prefix at or before cutoff."""
        if not isinstance(cutoff, datetime) or cutoff.tzinfo is None:
            raise CredentialAuditStorageError(
                "Archive cutoff must be a timezone-aware datetime."
            )
        cutoff = cutoff.astimezone(timezone.utc)

        with self._locked():
            self._recover_transaction_unlocked()
            archived = self._read_archive_verified_unlocked()
            checkpoint = archived[-1].event_hash if archived else None
            active_events = self._read_verified_unlocked(
                previous_hash=checkpoint
            )
            if not active_events:
                return ()

            raw_active = self.path.read_bytes() if self.path.exists() else b""
            lines = raw_active.splitlines(keepends=True)
            if len(lines) != len(active_events):
                raise CredentialAuditStorageError(
                    "Active audit log record boundaries are inconsistent."
                )

            selected_count = 0
            for event in active_events:
                try:
                    timestamp = datetime.fromisoformat(
                        event.timestamp.replace("Z", "+00:00")
                    ).astimezone(timezone.utc)
                except Exception:
                    raise CredentialAuditStorageError(
                        "Audit event timestamp is invalid."
                    ) from None
                if timestamp > cutoff:
                    break
                selected_count += 1

            if selected_count == 0:
                return ()

            selected_events = active_events[:selected_count]
            selected_bytes = b"".join(lines[:selected_count])
            remaining_bytes = b"".join(lines[selected_count:])

            existing_index_raw = (
                self.archive_index_path.read_bytes()
                if self.archive_index_path.exists()
                else b""
            )
            index = CredentialAuditArchiveIndex.from_jsonl(
                existing_index_raw,
                scope=self.scope,
                owner_id=self.owner_id,
            )
            previous_segment = index.segments[-1] if index.segments else None
            sequence = len(index.segments) + 1

            metadata = create_archive_segment_metadata(
                sequence=sequence,
                scope=self.scope,
                owner_id=self.owner_id,
                created_at=datetime.now(timezone.utc),
                events=selected_events,
                segment_bytes=selected_bytes,
                previous_segment_sha256=(
                    previous_segment.segment_sha256
                    if previous_segment else None
                ),
                previous_metadata_hash=(
                    previous_segment.metadata_hash
                    if previous_segment else None
                ),
            )

            new_index = CredentialAuditArchiveIndex(
                index.segments + (metadata,)
            ).to_jsonl()

            transaction_id = str(uuid.uuid4())
            segment_name = f"segment-{sequence:06d}.jsonl"
            staged_active_name = f".archive-{transaction_id}-active.new"
            staged_index_name = f".archive-{transaction_id}-index.new"
            backup_active_name = f".archive-{transaction_id}-active.old"
            backup_index_name = f".archive-{transaction_id}-index.old"

            old_active_exists = self.path.exists()
            old_index_exists = self.archive_index_path.exists()
            old_active = raw_active if old_active_exists else None
            old_index = existing_index_raw if old_index_exists else None

            self.archive_directory.mkdir(parents=True, exist_ok=True)
            if self.archive_directory.is_symlink():
                raise CredentialAuditStorageError(
                    "Audit archive directory cannot be a symlink."
                )

            segment_path = self.archive_directory / segment_name
            if segment_path.exists() or segment_path.is_symlink():
                raise CredentialAuditStorageError(
                    "Archive segment destination already exists."
                )

            for name, raw in (
                (staged_active_name, remaining_bytes),
                (staged_index_name, new_index),
            ):
                self._atomic_write(self.directory / name, raw)

            if old_active is not None:
                self._atomic_write(
                    self.directory / backup_active_name, old_active
                )
            if old_index is not None:
                self._atomic_write(
                    self.directory / backup_index_name, old_index
                )

            transaction = CredentialAuditArchiveTransaction.create(
                transaction_id=transaction_id,
                scope=self.scope,
                owner_id=self.owner_id,
                created_at=datetime.now(timezone.utc).isoformat(
                    timespec="microseconds"
                ).replace("+00:00", "Z"),
                stage="prepared",
                segment_filename=segment_name,
                segment_sha256=self._digest(selected_bytes),
                old_active_exists=old_active_exists,
                old_active_sha256=(
                    self._digest(old_active) if old_active is not None else None
                ),
                new_active_sha256=self._digest(remaining_bytes),
                old_index_exists=old_index_exists,
                old_index_sha256=(
                    self._digest(old_index) if old_index is not None else None
                ),
                new_index_sha256=self._digest(new_index),
                staged_active_filename=staged_active_name,
                staged_index_filename=staged_index_name,
                backup_active_filename=backup_active_name,
                backup_index_filename=backup_index_name,
            )
            self._write_transaction(transaction)
            self._atomic_write(segment_path, selected_bytes)
            self._recover_transaction_unlocked()
            return tuple(selected_events)

    def operation_statuses(self) -> tuple[CredentialOperationStatus, ...]:
        """Return conservative, read-only statuses for lifecycle operations."""
        terminal_types = {
            "initialize": "credential.initialized",
            "revoke": "credential.revoked",
            "rotate": "credential.rotated",
            "restore": "credential.restored",
            "delete_provider_entry": "credential.provider_entry_deleted",
            "delete_reference_state": "credential.reference_state_deleted",
        }

        with self._locked():
            self._recover_transaction_unlocked()
            archived, active = self._verify_combined_unlocked()
            events = archived + active

        def identity(event):
            return (
                event.scope,
                event.owner_id,
                event.credential_id,
                event.execution_id,
                event.harness_id,
                event.actor_type,
                event.actor_id,
            )

        starts = [
            event
            for event in events
            if event.event_type == "credential.operation_started"
            and event.outcome == "started"
            and event.reason_code in terminal_types
        ]

        groups = {}
        for event in events:
            if event.event_type == "credential.operation_started":
                if event.outcome != "started" or event.reason_code not in terminal_types:
                    continue
                operation = event.reason_code
            else:
                operation = next(
                    (
                        name
                        for name, event_type in terminal_types.items()
                        if event.event_type == event_type
                        and event.outcome in {"success", "failure"}
                    ),
                    None,
                )
                if operation is None:
                    continue

            groups.setdefault((identity(event), operation), []).append(event)

        results = {}

        for (_, operation), group_events in groups.items():
            expected_type = terminal_types[operation]
            pending = []
            terminals = []
            ambiguous = False

            def finalize():
                if not pending:
                    return

                if ambiguous or len(pending) != 1 or len(terminals) != 1:
                    status = "indeterminate"
                else:
                    status = (
                        "completed"
                        if terminals[0].outcome == "success"
                        else "failed"
                    )

                terminal_ids = tuple(item.event_id for item in terminals)
                for item in pending:
                    results[item.event_id] = (status, terminal_ids)

            for event in group_events:
                if (
                    event.event_type == "credential.operation_started"
                    and event.outcome == "started"
                ):
                    if pending:
                        if (
                            not ambiguous
                            and len(pending) == 1
                            and len(terminals) == 1
                        ):
                            finalize()
                            pending = []
                            terminals = []
                        elif ambiguous and len(terminals) >= len(pending):
                            finalize()
                            pending = []
                            terminals = []
                            ambiguous = False
                        else:
                            ambiguous = True

                    pending.append(event)
                    continue

                if event.event_type == expected_type and pending:
                    terminals.append(event)

            finalize()

        return tuple(
            CredentialOperationStatus(
                start_event_id=event.event_id,
                credential_id=event.credential_id,
                operation=event.reason_code,
                status=results.get(event.event_id, ("indeterminate", ()))[0],
                terminal_event_ids=results.get(event.event_id, ("indeterminate", ()))[1],
            )
            for event in starts
        )

    def verify(self) -> tuple[CredentialAuditEvent, ...]:
        with self._locked():
            self._recover_transaction_unlocked()
            archived = self._read_archive_verified_unlocked()
            checkpoint = archived[-1].event_hash if archived else None
            return self._read_verified_unlocked(previous_hash=checkpoint)

    def append(
        self,
        *,
        event_type: str,
        credential_id: str,
        actor_type: str,
        actor_id: str,
        outcome: str,
        owner_id: str | None = None,
        execution_id: str | None = None,
        harness_id: str | None = None,
        reason_code: str | None = None,
    ) -> CredentialAuditEvent:
        if owner_id is not None and owner_id != self.owner_id:
            raise CredentialAuditStorageError("Audit event owner mismatch.")

        with self._locked():
            self._recover_transaction_unlocked()
            archived = self._read_archive_verified_unlocked()
            checkpoint = archived[-1].event_hash if archived else None
            events = self._read_verified_unlocked(previous_hash=checkpoint)
            previous_hash = events[-1].event_hash if events else checkpoint

            try:
                event = create_audit_event(
                    event_type=event_type,
                    credential_id=credential_id,
                    scope=self.scope,
                    owner_id=self.owner_id,
                    actor_type=actor_type,
                    actor_id=actor_id,
                    execution_id=execution_id,
                    harness_id=harness_id,
                    outcome=outcome,
                    reason_code=reason_code,
                    previous_hash=previous_hash,
                )
                encoded = (
                    json.dumps(
                        event.to_dict(),
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                    ).encode("utf-8") + b"\n"
                )
            except (CredentialAuditError, TypeError, ValueError):
                raise CredentialAuditStorageError("Invalid audit event.") from None

            flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW

            descriptor = None
            try:
                descriptor = os.open(self.path, flags, 0o600)
                if os.name == "nt":
                    _secure_windows_acl(self.path, is_directory=False)
                else:
                    os.chmod(self.path, 0o600)

                with os.fdopen(descriptor, "ab", closefd=True) as stream:
                    descriptor = None
                    written = stream.write(encoded)
                    if written != len(encoded):
                        raise OSError("Incomplete audit append.")
                    stream.flush()
                    os.fsync(stream.fileno())

                if os.name != "nt":
                    directory_fd = os.open(self.directory, os.O_RDONLY)
                    try:
                        os.fsync(directory_fd)
                    finally:
                        os.close(directory_fd)
            except Exception:
                raise CredentialAuditStorageError(
                    "Audit event could not be durably appended."
                ) from None
            finally:
                if descriptor is not None:
                    os.close(descriptor)

            return event
