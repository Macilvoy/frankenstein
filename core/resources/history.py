from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class ResourceLockHistoryError(ValueError):
    """Raised when resource lock history cannot be safely read or written."""


@dataclass(frozen=True)
class ResourceLockHistoryEntry:
    history_id: str
    timestamp: str
    operation: str
    parent_history_id: str | None
    before_sha256: str
    after_sha256: str
    summary: tuple[dict[str, Any], ...]
    status: str


class ResourceLockHistory:
    """Append-only storage for exact resource lock transition snapshots."""

    _HASH_PATTERN = re.compile(r"^[0-9a-f]{64}$")
    _RECORD_FIELDS = {
        "schema_version",
        "history_id",
        "timestamp",
        "operation",
        "parent_history_id",
        "before_sha256",
        "after_sha256",
        "summary",
    }
    _MARKER_FIELDS = {"history_id", "committed_at"}
    _RESOLUTION_FIELDS = {"history_id", "resolution", "resolved_at"}

    def __init__(self, history_root: str | Path):
        self.root = Path(history_root)

    def _validate_root_path(self) -> None:
        """Reject symlinked history directories and their project ancestors."""
        candidates = [self.root, self.root.parent]

        # Registered project history normally lives at:
        # project/.frankenstein/history/resource-lock
        if self.root.parent.name == "history":
            metadata_path = self.root.parent.parent
            candidates.append(metadata_path)
            candidates.append(metadata_path.parent)

        for candidate in candidates:
            if candidate.is_symlink():
                raise ResourceLockHistoryError(
                    f"History path component must not be a symlink: "
                    f"{candidate}"
                )

        if self.root.exists() and not self.root.is_dir():
            raise ResourceLockHistoryError(
                "History root must be a real directory."
            )

    @staticmethod
    def _sha256(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        """Best-effort directory fsync on platforms that support it."""
        if os.name == "nt":
            return

        flags = os.O_RDONLY
        if hasattr(os, "O_DIRECTORY"):
            flags |= os.O_DIRECTORY

        fd = None
        try:
            fd = os.open(directory, flags)
            os.fsync(fd)
        except OSError:
            # Some filesystems do not support directory fsync.
            pass
        finally:
            if fd is not None:
                os.close(fd)

    @staticmethod
    def _write_file_sync(path: Path, content: bytes) -> None:
        with path.open("xb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())

    @classmethod
    def _atomic_write(cls, path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.",
            suffix=".tmp",
            dir=path.parent,
        )
        temp_path = Path(temp_name)

        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())

            os.replace(temp_path, path)
            cls._fsync_directory(path.parent)
        finally:
            temp_path.unlink(missing_ok=True)

    @staticmethod
    def _entry_id(value: str) -> str:
        try:
            parsed = uuid.UUID(value)
        except (ValueError, TypeError, AttributeError) as exc:
            raise ResourceLockHistoryError(
                f"Invalid history ID: {value!r}"
            ) from exc

        if str(parsed) != value:
            raise ResourceLockHistoryError(
                f"Invalid history ID: {value!r}"
            )
        return value

    @staticmethod
    def _validate_timestamp(value: Any, field: str) -> None:
        if not isinstance(value, str) or not value:
            raise ValueError(f"Invalid {field} timestamp.")

        try:
            parsed = datetime.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"Invalid {field} timestamp.") from exc

        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise ValueError(f"{field} timestamp must include a timezone.")

    @classmethod
    def _validate_hash(cls, value: Any, field: str) -> None:
        if not isinstance(value, str) or not cls._HASH_PATTERN.fullmatch(value):
            raise ValueError(f"Invalid {field} checksum.")

    @staticmethod
    def _read_regular_file(path: Path) -> bytes:
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular file: {path.name}")
        return path.read_bytes()

    def prepare_transition(
        self,
        before: bytes,
        after: bytes,
        *,
        operation: str,
        summary: tuple[dict[str, Any], ...] = (),
        parent_history_id: str | None = None,
    ) -> ResourceLockHistoryEntry:
        """Persist and verify an immutable, initially prepared transition."""
        if operation not in {"activate", "rollback"}:
            raise ResourceLockHistoryError(
                f"Unsupported history operation: {operation!r}"
            )

        if not isinstance(before, bytes) or not isinstance(after, bytes):
            raise ResourceLockHistoryError("Lock snapshots must be bytes.")

        if not isinstance(summary, (tuple, list)) or not all(
            isinstance(item, dict) for item in summary
        ):
            raise ResourceLockHistoryError(
                "History summary must contain only objects."
            )

        if parent_history_id is not None:
            self._entry_id(parent_history_id)

        history_id = str(uuid.uuid4())
        timestamp = datetime.now(timezone.utc).isoformat()

        record = {
            "schema_version": 1,
            "history_id": history_id,
            "timestamp": timestamp,
            "operation": operation,
            "parent_history_id": parent_history_id,
            "before_sha256": self._sha256(before),
            "after_sha256": self._sha256(after),
            "summary": list(summary),
        }

        try:
            self._validate_root_path()
            self.root.mkdir(parents=True, exist_ok=True)
            self._validate_root_path()
            if not self.root.is_dir():
                raise ResourceLockHistoryError(
                    "History root must be a real directory."
                )

            destination = self.root / history_id
            temporary = Path(tempfile.mkdtemp(
                prefix=".pending-",
                dir=self.root,
            ))

            try:
                self._write_file_sync(temporary / "before.yaml", before)
                self._write_file_sync(temporary / "after.yaml", after)

                record_bytes = json.dumps(
                    record,
                    sort_keys=True,
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
                self._write_file_sync(temporary / "record.json", record_bytes)

                if self._sha256(
                    self._read_regular_file(temporary / "before.yaml")
                ) != record["before_sha256"]:
                    raise ResourceLockHistoryError(
                        "Before snapshot verification failed."
                    )

                if self._sha256(
                    self._read_regular_file(temporary / "after.yaml")
                ) != record["after_sha256"]:
                    raise ResourceLockHistoryError(
                        "After snapshot verification failed."
                    )

                self._fsync_directory(temporary)
                os.replace(temporary, destination)
                self._fsync_directory(self.root)

            except Exception:
                shutil.rmtree(temporary, ignore_errors=True)
                raise

        except ResourceLockHistoryError:
            raise
        except OSError as exc:
            raise ResourceLockHistoryError(
                f"Cannot prepare resource lock history: {exc}"
            ) from exc

        return self.get_entry(history_id)

    def mark_committed(self, history_id: str) -> ResourceLockHistoryEntry:
        """Add the commit marker after the active lock has been replaced."""
        entry = self.get_entry(history_id)

        if entry.status == "committed":
            return entry

        if entry.status == "abandoned":
            raise ResourceLockHistoryError(
                "An abandoned history entry cannot be committed."
            )

        marker = {
            "history_id": history_id,
            "committed_at": datetime.now(timezone.utc).isoformat(),
        }
        marker_bytes = json.dumps(
            marker,
            sort_keys=True,
            indent=2,
        ).encode("utf-8")

        try:
            self._atomic_write(
                self.root / history_id / "committed.json",
                marker_bytes,
            )
        except OSError as exc:
            raise ResourceLockHistoryError(
                f"Cannot write history commit marker: {exc}"
            ) from exc

        return self.get_entry(history_id)

    def mark_abandoned(self, history_id: str) -> ResourceLockHistoryEntry:
        """Append an explicit abandonment resolution to a prepared transition."""
        entry = self.get_entry(history_id)

        if entry.status == "abandoned":
            return entry

        if entry.status == "committed":
            raise ResourceLockHistoryError(
                "A committed history entry cannot be abandoned."
            )

        marker = {
            "history_id": history_id,
            "resolution": "abandoned",
            "resolved_at": datetime.now(timezone.utc).isoformat(),
        }
        marker_bytes = json.dumps(
            marker,
            sort_keys=True,
            indent=2,
        ).encode("utf-8")

        try:
            self._atomic_write(
                self.root / history_id / "resolution.json",
                marker_bytes,
            )
        except OSError as exc:
            raise ResourceLockHistoryError(
                f"Cannot write history resolution: {exc}"
            ) from exc

        return self.get_entry(history_id)

    def read_snapshot(self, history_id: str, *, after: bool) -> bytes:
        """Read a snapshot only after verifying its recorded checksum."""
        entry = self.get_entry(history_id)
        filename = "after.yaml" if after else "before.yaml"
        expected = entry.after_sha256 if after else entry.before_sha256

        try:
            content = self._read_regular_file(
                self.root / history_id / filename
            )
        except (OSError, ValueError) as exc:
            raise ResourceLockHistoryError(
                f"Cannot safely read history snapshot '{filename}': {exc}"
            ) from exc

        if self._sha256(content) != expected:
            raise ResourceLockHistoryError(
                f"History snapshot integrity check failed: "
                f"{history_id}/{filename}."
            )

        return content

    def get_entry(self, history_id: str) -> ResourceLockHistoryEntry:
        self._validate_root_path()
        history_id = self._entry_id(history_id)
        directory = self.root / history_id

        try:
            if directory.is_symlink() or not directory.is_dir():
                raise ValueError("History entry must be a real directory.")

            expected_files = {
                "before.yaml", "after.yaml", "record.json",
                "committed.json", "resolution.json",
            }
            actual_names = {item.name for item in directory.iterdir()}
            required_files = {"before.yaml", "after.yaml", "record.json"}
            if (
                not required_files.issubset(actual_names)
                or not actual_names.issubset(expected_files)
            ):
                raise ValueError(
                    "History entry contains missing or unexpected files."
                )

            record_bytes = self._read_regular_file(directory / "record.json")
            record = json.loads(record_bytes.decode("utf-8"))

            if not isinstance(record, dict):
                raise ValueError("History record must be an object.")

            if set(record) != self._RECORD_FIELDS:
                raise ValueError("Invalid history record fields.")

            if record["schema_version"] != 1 or type(
                record["schema_version"]
            ) is not int:
                raise ValueError("Unsupported history schema version.")

            if record["history_id"] != history_id:
                raise ValueError("Invalid history record identity.")

            self._validate_timestamp(record["timestamp"], "History")
            if record["operation"] not in {"activate", "rollback"}:
                raise ValueError("Invalid history operation.")

            parent_id = record["parent_history_id"]
            if parent_id is not None:
                self._entry_id(parent_id)

            self._validate_hash(record["before_sha256"], "Before")
            self._validate_hash(record["after_sha256"], "After")

            summary = record["summary"]
            if not isinstance(summary, list) or not all(
                isinstance(item, dict) for item in summary
            ):
                raise ValueError("Invalid history summary.")

            before = self._read_regular_file(directory / "before.yaml")
            after = self._read_regular_file(directory / "after.yaml")

            if self._sha256(before) != record["before_sha256"]:
                raise ValueError("Before snapshot checksum mismatch.")

            if self._sha256(after) != record["after_sha256"]:
                raise ValueError("After snapshot checksum mismatch.")

            marker_path = directory / "committed.json"
            resolution_path = directory / "resolution.json"
            has_commit = marker_path.exists() or marker_path.is_symlink()
            has_resolution = (
                resolution_path.exists() or resolution_path.is_symlink()
            )

            if has_commit and has_resolution:
                raise ValueError(
                    "Conflicting terminal history markers."
                )

            status = "prepared"

            if has_commit:
                marker_bytes = self._read_regular_file(marker_path)
                marker = json.loads(marker_bytes.decode("utf-8"))

                if not isinstance(marker, dict):
                    raise ValueError("Commit marker must be an object.")

                if set(marker) != self._MARKER_FIELDS:
                    raise ValueError("Invalid commit marker fields.")

                if marker["history_id"] != history_id:
                    raise ValueError("Invalid commit marker identity.")

                self._validate_timestamp(
                    marker["committed_at"],
                    "Commit",
                )
                status = "committed"

            if has_resolution:
                marker_bytes = self._read_regular_file(resolution_path)
                marker = json.loads(marker_bytes.decode("utf-8"))

                if not isinstance(marker, dict):
                    raise ValueError("Resolution marker must be an object.")

                if set(marker) != self._RESOLUTION_FIELDS:
                    raise ValueError("Invalid resolution marker fields.")

                if marker["history_id"] != history_id:
                    raise ValueError("Invalid resolution marker identity.")

                if marker["resolution"] != "abandoned":
                    raise ValueError("Unsupported history resolution.")

                self._validate_timestamp(
                    marker["resolved_at"],
                    "Resolution",
                )
                status = "abandoned"

            return ResourceLockHistoryEntry(
                history_id=history_id,
                timestamp=record["timestamp"],
                operation=record["operation"],
                parent_history_id=parent_id,
                before_sha256=record["before_sha256"],
                after_sha256=record["after_sha256"],
                summary=tuple(summary),
                status=status,
            )

        except ResourceLockHistoryError:
            raise
        except (OSError, ValueError, KeyError, TypeError, UnicodeDecodeError) as exc:
            raise ResourceLockHistoryError(
                f"Invalid or incomplete history entry '{history_id}': {exc}"
            ) from exc

    def list_entries(self) -> tuple[ResourceLockHistoryEntry, ...]:
        """Return all valid entries in timestamp and ID order."""
        self._validate_root_path()
        if not self.root.exists() and not self.root.is_symlink():
            return ()

        try:
            if self.root.is_symlink() or not self.root.is_dir():
                raise ValueError("History root must be a real directory.")

            directories = sorted(
                path for path in self.root.iterdir()
                if not path.name.startswith(".pending-")
            )
        except OSError as exc:
            raise ResourceLockHistoryError(
                f"Cannot enumerate resource lock history: {exc}"
            ) from exc
        except ValueError as exc:
            raise ResourceLockHistoryError(str(exc)) from exc

        entries = []
        for path in directories:
            if path.is_symlink() or not path.is_dir():
                raise ResourceLockHistoryError(
                    f"Unexpected item in resource lock history: {path.name}"
                )
            entries.append(self.get_entry(path.name))

        return tuple(sorted(
            entries,
            key=lambda item: (item.timestamp, item.history_id),
        ))
