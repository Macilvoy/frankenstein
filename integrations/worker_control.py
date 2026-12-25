"""Same-user control requests for a running worker.

The control channel is deliberately separate from worker status telemetry.
It carries only a one-shot graceful-stop request; it cannot change task state
or bypass execution authorization.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path


class WorkerControlError(RuntimeError):
    """Worker control storage is unavailable or invalid."""


class WorkerControlStore:
    SCHEMA_VERSION = 1

    def __init__(self, worker_id: str, directory: str | Path | None = None) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        self.worker_id = worker_id
        if directory is None:
            from integrations.worker_status import WorkerStatusStore
            self.directory = WorkerStatusStore(worker_id).directory
        else:
            self.directory = Path(directory)
        token = hashlib.sha256(worker_id.encode("utf-8")).hexdigest()
        self.path = self.directory / f"{token}.control.json"

    def clear(self) -> None:
        """Remove an old request before a newly started worker accepts control."""
        self._validate_paths()
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            raise WorkerControlError("Cannot clear stale worker control request.") from exc

    def request_stop(self) -> None:
        """Atomically publish a graceful-stop request for this worker identity."""
        self.directory.mkdir(parents=True, exist_ok=True)
        self._validate_paths()
        document = {
            "schema_version": self.SCHEMA_VERSION,
            "worker_id": self.worker_id,
            "command": "graceful_stop",
            "requested_at": datetime.now(timezone.utc).isoformat(),
        }
        temporary: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(document, stream, sort_keys=True, separators=(",", ":"))
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
            temporary = None
            if os.name != "nt":
                self.directory.chmod(0o700)
                self.path.chmod(0o600)
        except OSError as exc:
            raise WorkerControlError("Cannot publish worker control request.") from exc
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def consume_stop_request(self) -> bool:
        """Consume one valid stop request; malformed requests fail closed."""
        self._validate_paths()
        if not self.path.exists():
            return False
        try:
            document = json.loads(self.path.read_text(encoding="utf-8"))
            if (
                not isinstance(document, dict)
                or document.get("schema_version") != self.SCHEMA_VERSION
                or document.get("worker_id") != self.worker_id
                or document.get("command") != "graceful_stop"
                or not isinstance(document.get("requested_at"), str)
            ):
                raise WorkerControlError("Worker control request is invalid.")
            timestamp = datetime.fromisoformat(document["requested_at"])
            if timestamp.tzinfo is None:
                raise ValueError("timestamp must include a timezone")
            self.path.unlink()
            return True
        except WorkerControlError:
            raise
        except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise WorkerControlError("Worker control request is unreadable or invalid.") from exc

    def _validate_paths(self) -> None:
        if self.directory.is_symlink() or self.path.is_symlink():
            raise WorkerControlError("Worker control paths must not be symlinks.")
