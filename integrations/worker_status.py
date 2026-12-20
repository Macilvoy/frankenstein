"""Cross-process worker status publication.

Status is operational telemetry, not an authorization or execution source of truth.
A lifetime-held OS lock prevents two processes from publishing the same worker ID.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class WorkerStatusError(RuntimeError):
    """Worker status storage is unavailable or unsafe."""


class WorkerStatusStore:
    SCHEMA_VERSION = 1

    def __init__(self, worker_id: str, directory: str | Path | None = None) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        self.worker_id = worker_id
        self.directory = Path(directory) if directory is not None else self.default_directory()
        token = hashlib.sha256(worker_id.encode("utf-8")).hexdigest()
        self.path = self.directory / f"{token}.json"
        self.lock_path = self.directory / f"{token}.lock"
        self._lock_file = None
        self._started_at = None

    @staticmethod
    def default_directory() -> Path:
        system = platform.system()
        if system == "Windows":
            base = os.environ.get("LOCALAPPDATA")
            if not base:
                raise WorkerStatusError("LOCALAPPDATA is not defined.")
            return Path(base) / "Frankenstein" / "workers"
        if system == "Darwin":
            return Path.home() / "Library" / "Application Support" / "Frankenstein" / "workers"
        if system == "Linux":
            base = Path(os.environ.get("XDG_STATE_HOME", Path.home() / ".local" / "state"))
            return base / "frankenstein" / "workers"
        raise WorkerStatusError(f"Unsupported operating system: {system}")

    def acquire(self) -> None:
        if self._lock_file is not None:
            raise WorkerStatusError("Worker status lock is already held.")
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.directory.is_symlink() or self.lock_path.is_symlink() or self.path.is_symlink():
            raise WorkerStatusError("Worker status paths must not be symlinks.")
        handle = self.lock_path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\\0")
                    handle.flush()
                handle.seek(0)
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise WorkerStatusError("A worker with this ID already owns the status lease.") from exc
            else:
                import fcntl
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    raise WorkerStatusError("A worker with this ID already owns the status lease.") from exc
            self._lock_file = handle
            self._started_at = datetime.now(timezone.utc).isoformat()
        except Exception:
            handle.close()
            raise

    def publish(self, snapshot: dict[str, Any], *, health: dict[str, Any] | None = None) -> None:
        if self._lock_file is None:
            raise WorkerStatusError("Worker status lease has not been acquired.")
        document = {
            "schema_version": self.SCHEMA_VERSION,
            "worker_id": self.worker_id,
            "pid": os.getpid(),
            "started_at": self._started_at,
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "service": snapshot,
            "health": health,
        }
        self.directory.mkdir(parents=True, exist_ok=True)
        if self.directory.is_symlink() or self.path.is_symlink():
            raise WorkerStatusError("Worker status paths must not be symlinks.")
        if os.name != "nt":
            self.directory.chmod(0o700)
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.directory,
                prefix=f".{self.path.name}.", suffix=".tmp", delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                json.dump(document, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            temp_path = None
            if os.name != "nt":
                self.path.chmod(0o600)
        except OSError as exc:
            raise WorkerStatusError("Cannot publish worker status.") from exc
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

    def close(
        self,
        snapshot: dict[str, Any] | None = None,
        *,
        health: dict[str, Any] | None = None,
    ) -> None:
        handle = self._lock_file
        if handle is None:
            return
        try:
            if snapshot is not None:
                self.publish(snapshot, health=health)
        finally:
            self._lock_file = None
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            handle.close()

    @classmethod
    def read(cls, worker_id: str, directory: str | Path | None = None) -> dict[str, Any] | None:
        store = cls(worker_id, directory)
        if store.directory.is_symlink() or store.path.is_symlink():
            raise WorkerStatusError("Worker status paths must not be symlinks.")
        if not store.path.exists():
            return None
        try:
            document = json.loads(store.path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise WorkerStatusError("Worker status record is unreadable.") from exc
        if (
            not isinstance(document, dict)
            or document.get("schema_version") != cls.SCHEMA_VERSION
            or document.get("worker_id") != worker_id
            or not isinstance(document.get("pid"), int)
            or not isinstance(document.get("service"), dict)
        ):
            raise WorkerStatusError("Worker status record is invalid.")
        try:
            updated = datetime.fromisoformat(str(document["updated_at"]))
            if updated.tzinfo is None:
                raise ValueError("timestamp must include a timezone")
            age = max(0.0, (datetime.now(timezone.utc) - updated).total_seconds())
        except (KeyError, TypeError, ValueError) as exc:
            raise WorkerStatusError("Worker status timestamp is invalid.") from exc
        document["heartbeat_age_seconds"] = round(age, 1)
        document["heartbeat_stale"] = age > 15.0
        pid = document["pid"]
        if isinstance(pid, bool) or pid < 1:
            raise WorkerStatusError("Worker status PID is invalid.")
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
            kernel32.OpenProcess.restype = wintypes.HANDLE
            kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
            kernel32.WaitForSingleObject.restype = wintypes.DWORD
            kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
            process = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
            if not process:
                document["process_alive"] = ctypes.get_last_error() == 5
            else:
                try:
                    document["process_alive"] = kernel32.WaitForSingleObject(process, 0) == 0x00000102
                finally:
                    kernel32.CloseHandle(process)
        else:
            try:
                os.kill(pid, 0)
                document["process_alive"] = True
            except PermissionError:
                document["process_alive"] = True
            except (ProcessLookupError, OSError):
                document["process_alive"] = False
        return document
