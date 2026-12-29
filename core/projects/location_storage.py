
from __future__ import annotations

import json
import os
import platform
import shutil
import tempfile
import warnings
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Iterator
from uuid import UUID

from core.config.loader import ConfigError, validate_config
from core.projects.location_models import (
    ProjectLocation,
    ProjectLocationRegistryData,
    RegisteredProject,
)


class ProjectLocationStorageError(Exception):
    """Raised when persistent project registry storage fails."""


class ProjectLocationStorage:
    """Persistent, validated storage for project checkout registrations."""

    SCHEMA_VERSION = 1
    REGISTRY_FILENAME = "projects.json"
    BACKUP_FILENAME = "projects.json.bak"
    LOCK_FILENAME = "projects.lock"

    def __init__(self, registry_dir: str | Path | None = None):
        self.registry_dir = (
            Path(registry_dir).expanduser()
            if registry_dir is not None
            else self._default_registry_dir()
        )
        self.registry_path = self.registry_dir / self.REGISTRY_FILENAME
        self.backup_path = self.registry_dir / self.BACKUP_FILENAME
        self.lock_path = self.registry_dir / self.LOCK_FILENAME

    @staticmethod
    def _default_registry_dir() -> Path:
        system = platform.system()

        if system == "Windows":
            base = os.environ.get("LOCALAPPDATA")
            if not base:
                raise ProjectLocationStorageError(
                    "LOCALAPPDATA is not defined; cannot locate the "
                    "Frankenstein registry directory."
                )
            return Path(base) / "Frankenstein" / "registry"

        if system == "Darwin":
            return (
                Path.home()
                / "Library"
                / "Application Support"
                / "Frankenstein"
                / "registry"
            )

        if system == "Linux":
            base = os.environ.get("XDG_DATA_HOME")
            data_home = (
                Path(base).expanduser()
                if base
                else Path.home() / ".local" / "share"
            )
            return data_home / "frankenstein" / "registry"

        raise ProjectLocationStorageError(
            f"Unsupported operating system: {system}"
        )

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Acquire an exclusive cross-process lock."""
        if self.registry_dir.is_symlink():
            raise ProjectLocationStorageError(
                "Registry directory must not be a symlink."
            )

        self.registry_dir.mkdir(parents=True, exist_ok=True)

        if self.registry_dir.is_symlink() or not self.registry_dir.is_dir():
            raise ProjectLocationStorageError(
                "Registry directory must be a real directory."
            )

        if self.lock_path.is_symlink():
            raise ProjectLocationStorageError(
                "Registry lock file must not be a symlink."
            )

        with self.lock_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt

                # Lock byte zero before initializing it. Initializing the
                # byte before locking races when multiple processes create
                # the registry lock file at the same time.
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
                try:
                    lock_file.seek(0, os.SEEK_END)
                    if lock_file.tell() == 0:
                        lock_file.write(b"\0")
                        lock_file.flush()
                    yield
                finally:
                    lock_file.seek(0)
                    msvcrt.locking(
                        lock_file.fileno(), msvcrt.LK_UNLCK, 1
                    )
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _empty_data() -> ProjectLocationRegistryData:
        return ProjectLocationRegistryData(
            schema_version=ProjectLocationStorage.SCHEMA_VERSION,
            projects=MappingProxyType({}),
        )

    @staticmethod
    def _to_document(
        data: ProjectLocationRegistryData,
    ) -> dict:
        projects = {}

        for project_id, project in data.projects.items():
            projects[project_id] = {
                "active_location_id": (
                    str(project.active_location_id)
                    if project.active_location_id is not None
                    else None
                ),
                "locations": [
                    {
                        "location_id": str(location.location_id),
                        "display_path": str(location.display_path),
                        "canonical_path": str(location.canonical_path),
                        "registered_at": location.registered_at,
                        "last_verified_at": location.last_verified_at,
                        "manifest_sha256": location.manifest_sha256,
                    }
                    for location in project.locations
                ],
            }

        return {
            "schema_version": data.schema_version,
            "projects": projects,
        }

    @staticmethod
    def _validate_domain_invariants(
        data: ProjectLocationRegistryData,
    ) -> None:
        """Validate relationships that JSON Schema cannot express."""
        seen_location_ids = set()
        seen_canonical_paths = set()

        for project_id, project in data.projects.items():
            if project.project_id != project_id:
                raise ProjectLocationStorageError(
                    f"Project key '{project_id}' does not match "
                    f"its record ID '{project.project_id}'."
                )

            project_location_ids = set()

            for location in project.locations:
                location_id = location.location_id

                if location_id in seen_location_ids:
                    raise ProjectLocationStorageError(
                        f"Duplicate location UUID across registry: "
                        f"'{location_id}'."
                    )

                seen_location_ids.add(location_id)
                project_location_ids.add(location_id)

                canonical_path_key = os.path.normcase(
                    os.path.normpath(str(location.canonical_path))
                )
                if canonical_path_key in seen_canonical_paths:
                    raise ProjectLocationStorageError(
                        "Duplicate canonical checkout path across registry: "
                        f"'{location.canonical_path}'."
                    )
                seen_canonical_paths.add(canonical_path_key)

            if (
                project.active_location_id is not None
                and project.active_location_id not in project_location_ids
            ):
                raise ProjectLocationStorageError(
                    f"Project '{project_id}' references an active location "
                    f"'{project.active_location_id}' that is not registered "
                    "under that project."
                )

    @staticmethod
    def _from_document(document: dict) -> ProjectLocationRegistryData:
        projects = {}

        for project_id, project_data in document["projects"].items():
            locations = tuple(
                ProjectLocation(
                    location_id=UUID(item["location_id"]),
                    display_path=Path(item["display_path"]),
                    canonical_path=Path(item["canonical_path"]),
                    registered_at=item["registered_at"],
                    last_verified_at=item["last_verified_at"],
                    manifest_sha256=item["manifest_sha256"],
                )
                for item in project_data["locations"]
            )

            active_id = project_data["active_location_id"]

            projects[project_id] = RegisteredProject(
                project_id=project_id,
                locations=locations,
                active_location_id=(
                    UUID(active_id) if active_id is not None else None
                ),
            )

        data = ProjectLocationRegistryData(
            schema_version=document["schema_version"],
            projects=MappingProxyType(projects),
        )
        ProjectLocationStorage._validate_domain_invariants(data)
        return data

    @staticmethod
    def _reject_duplicate_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate JSON key: {key!r}")
            result[key] = value
        return result

    @staticmethod
    def _decode_and_validate(raw: bytes, source: Path) -> dict:
        try:
            document = json.loads(
                raw.decode("utf-8-sig"),
                object_pairs_hook=ProjectLocationStorage._reject_duplicate_keys,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise ProjectLocationStorageError(
                f"Invalid registry JSON in '{source}': {exc}"
            ) from exc

        if not isinstance(document, dict):
            raise ProjectLocationStorageError(
                f"Registry '{source}' must contain a JSON object."
            )

        try:
            validate_config(
                document,
                "project-registry",
                source=source,
            )
        except ConfigError as exc:
            raise ProjectLocationStorageError(str(exc)) from exc

        return document

    def _read_valid_file(self, path: Path) -> tuple[bytes, dict]:
        if path.is_symlink() or not path.is_file():
            raise ProjectLocationStorageError(
                f"Registry file must be a regular, non-symlink file: '{path}'."
            )

        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ProjectLocationStorageError(
                f"Cannot read registry file '{path}': {exc}"
            ) from exc

        document = self._decode_and_validate(raw, path)
        # JSON Schema cannot express registry-wide relationships. Validate
        # those before a file can be trusted as either primary or backup.
        self._from_document(document)
        return raw, document

    def _atomic_write(self, destination: Path, content: bytes) -> None:
        """Write bytes through a temporary file in the destination directory."""
        temp_path = None

        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                dir=self.registry_dir,
                prefix=f".{destination.name}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                temp_file.write(content)
                temp_file.flush()
                os.fsync(temp_file.fileno())

            os.replace(temp_path, destination)
            temp_path = None

            if os.name != "nt":
                directory_fd = os.open(self.registry_dir, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)

        except OSError as exc:
            raise ProjectLocationStorageError(
                f"Cannot atomically write '{destination}': {exc}"
            ) from exc
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _preserve_corrupt_primary(self) -> Path:
        timestamp = datetime.now(timezone.utc).strftime(
            "%Y%m%dT%H%M%S%fZ"
        )
        destination = self.registry_dir / (
            f"projects.corrupt-{timestamp}.json"
        )

        try:
            shutil.copy2(self.registry_path, destination)
        except OSError as exc:
            raise ProjectLocationStorageError(
                "Cannot preserve the invalid primary registry; "
                "recovery was stopped to avoid losing data."
            ) from exc

        return destination

    def _load_unlocked(self) -> ProjectLocationRegistryData:
        # Never follow registry-file symlinks or recover around them.
        # Doing so could silently trust or overwrite an external target.
        for path, label in (
            (self.registry_path, "primary registry"),
            (self.backup_path, "registry backup"),
        ):
            if path.is_symlink():
                raise ProjectLocationStorageError(
                    f"The {label} file must not be a symlink: '{path}'."
                )

        # is_symlink() also detects broken symlinks, which exists()
        # intentionally reports as False.
        primary_exists = (
            self.registry_path.exists() or self.registry_path.is_symlink()
        )
        backup_exists = (
            self.backup_path.exists() or self.backup_path.is_symlink()
        )

        if not primary_exists and not backup_exists:
            return self._empty_data()

        primary_error = None

        if primary_exists:
            try:
                _, document = self._read_valid_file(self.registry_path)
                return self._from_document(document)
            except ProjectLocationStorageError as exc:
                primary_error = exc

        if backup_exists:
            try:
                backup_raw, backup_document = self._read_valid_file(
                    self.backup_path
                )
            except ProjectLocationStorageError as backup_error:
                raise ProjectLocationStorageError(
                    "Neither the primary registry nor its backup is valid. "
                    f"Primary: {primary_error or 'missing'}. "
                    f"Backup: {backup_error}"
                ) from backup_error

            if primary_exists:
                preserved = self._preserve_corrupt_primary()
                message = (
                    "The primary project registry was corrupt and has been "
                    f"preserved at '{preserved}'. The validated backup was restored."
                )
            else:
                message = (
                    "The primary project registry was missing. "
                    "The validated backup was restored."
                )

            self._atomic_write(self.registry_path, backup_raw)
            warnings.warn(message, RuntimeWarning, stacklevel=2)

            return self._from_document(backup_document)

        raise ProjectLocationStorageError(
            "The primary registry is invalid and no backup exists. "
            f"The original file has been preserved. Details: {primary_error}"
        )

    def load(self) -> ProjectLocationRegistryData:
        """Load the registry, recovering from a validated backup if needed."""
        with self._locked():
            return self._load_unlocked()

    def _save_unlocked(self, data: ProjectLocationRegistryData) -> None:
        self._validate_domain_invariants(data)
        document = self._to_document(data)

        try:
            validate_config(
                document,
                "project-registry",
                source="<registry-write>",
            )
        except ConfigError as exc:
            raise ProjectLocationStorageError(
                f"Refusing to save invalid registry data: {exc}"
            ) from exc

        content = (
            json.dumps(
                document,
                indent=2,
                ensure_ascii=False,
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")

        # Validate existing state before replacing anything.
        if self.registry_path.exists():
            previous_raw, _ = self._read_valid_file(self.registry_path)
            self._atomic_write(self.backup_path, previous_raw)
        elif self.backup_path.exists():
            # A missing primary with an existing backup must not be
            # overwritten until the backup has been validated.
            self._read_valid_file(self.backup_path)

        self._atomic_write(self.registry_path, content)

    def save(self, data: ProjectLocationRegistryData) -> None:
        """Validate and persist a complete registry snapshot."""
        with self._locked():
            self._load_unlocked()
            self._save_unlocked(data)

    def update(
        self,
        mutator: Callable[
            [ProjectLocationRegistryData],
            ProjectLocationRegistryData,
        ],
    ) -> ProjectLocationRegistryData:
        """Apply a change while holding the lock across the full transaction."""
        with self._locked():
            current = self._load_unlocked()
            updated = mutator(current)

            if not isinstance(updated, ProjectLocationRegistryData):
                raise ProjectLocationStorageError(
                    "Registry update callback must return "
                    "ProjectLocationRegistryData."
                )

            self._save_unlocked(updated)
            return updated
