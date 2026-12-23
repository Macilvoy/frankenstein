from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

from core.orchestrator.models import TaskResourceReference
from core.resources.resolver import (
    ResolvedResource,
    ResourceResolutionError,
    TYPE_DIRECTORIES,
)


_SAFE_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
_CONTENT_NAME = "content.md"


class TaskResourceStore:
    """Immutable, task-ID-isolated storage for explicitly pinned resource content.

    Callers provide content as text; this API never accepts caller-selected
    filesystem paths. A package is published by atomically renaming a staged
    directory into its deterministic task-private location.
    """

    def __init__(self, root: str | Path) -> None:
        configured_root = Path(root).expanduser()
        configured_root.mkdir(parents=True, exist_ok=True)
        if configured_root.is_symlink() or not configured_root.is_dir():
            raise ResourceResolutionError("Task resource store root must be a real directory.")
        self.root = configured_root.resolve(strict=True)

    @staticmethod
    def _validate_task_id(task_id: str) -> None:
        if (
            not isinstance(task_id, str)
            or task_id in {".", ".."}
            or not _SAFE_TASK_ID.fullmatch(task_id)
        ):
            raise ResourceResolutionError("Task ID is not a safe path segment.")

    def _directory(self, path: Path, *, create: bool) -> Path:
        """Create/check a store-owned directory without following symlinks."""
        try:
            relative = path.relative_to(self.root)
        except ValueError as exc:
            raise ResourceResolutionError("Task resource path escapes its store.") from exc

        current = self.root
        for part in relative.parts:
            current = current / part
            if current.is_symlink():
                raise ResourceResolutionError(
                    f"Task resource store path contains a symlink: {current}"
                )
            if create:
                current.mkdir(exist_ok=True)
            if current.exists() and not current.is_dir():
                raise ResourceResolutionError(
                    f"Task resource store path is not a directory: {current}"
                )
        return current

    @staticmethod
    def _checksum(content: bytes) -> str:
        return hashlib.sha256(content).hexdigest()

    def _package_path(
        self, task_id: str, reference: TaskResourceReference, *, create_parent: bool
    ) -> Path:
        self._validate_task_id(task_id)
        try:
            type_directory = TYPE_DIRECTORIES[reference.type]
        except KeyError as exc:
            raise ResourceResolutionError(
                f"Unsupported task resource type: {reference.type!r}"
            ) from exc

        parent = self.root / task_id / type_directory / reference.id
        self._directory(parent, create=create_parent)
        package = parent / reference.version
        if package.is_symlink():
            raise ResourceResolutionError("Task resource package must not be a symlink.")
        try:
            package.relative_to(self.root)
        except ValueError as exc:
            raise ResourceResolutionError("Task resource package escapes its store.") from exc
        return package

    def install(
        self,
        task_id: str,
        reference: TaskResourceReference,
        content: str,
    ) -> ResolvedResource:
        """Install content for one exact reference; identical repeats are idempotent."""
        if not isinstance(reference, TaskResourceReference):
            raise TypeError("reference must be a TaskResourceReference.")
        if not isinstance(content, str):
            raise TypeError("Task resource content must be text.")
        content_bytes = content.encode("utf-8")
        actual_checksum = self._checksum(content_bytes)
        if actual_checksum != reference.checksum.lower():
            raise ResourceResolutionError(
                f"Task resource checksum mismatch for '{reference.id}@{reference.version}'."
            )

        package = self._package_path(task_id, reference, create_parent=True)
        if package.exists():
            return self.resolve(task_id, reference)

        parent = package.parent
        staging = Path(tempfile.mkdtemp(prefix=".staging-", dir=parent))
        manifest = {
            "schema_version": 1,
            "id": reference.id,
            "type": reference.type,
            "version": reference.version,
            "description": "Task-scoped immutable resource package",
            "content_path": _CONTENT_NAME,
            "checksum": actual_checksum,
            "metadata": {"scope": "task", "task_id": task_id},
        }
        try:
            content_path = staging / _CONTENT_NAME
            with content_path.open("xb") as stream:
                stream.write(content_bytes)
                stream.flush()
                os.fsync(stream.fileno())
            manifest_path = staging / "resource.json"
            with manifest_path.open("x", encoding="utf-8", newline="\n") as stream:
                json.dump(manifest, stream, ensure_ascii=False, sort_keys=True)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())

            try:
                os.rename(staging, package)
            except OSError:
                # A concurrent installer may have published the same version.
                if not package.exists():
                    raise
                return self.resolve(task_id, reference)
        finally:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)

        return self.resolve(task_id, reference)

    def resolve(
        self, task_id: str, reference: TaskResourceReference
    ) -> ResolvedResource:
        """Read and re-verify an exact task package pinned by checksum."""
        if not isinstance(reference, TaskResourceReference):
            raise TypeError("reference must be a TaskResourceReference.")
        package = self._package_path(task_id, reference, create_parent=False)
        if package.is_symlink() or not package.is_dir():
            raise ResourceResolutionError(
                f"Task resource package not found: '{reference.id}@{reference.version}'."
            )

        manifest_path = package / "resource.json"
        content_path = package / _CONTENT_NAME
        for path in (manifest_path, content_path):
            if path.is_symlink() or not path.is_file():
                raise ResourceResolutionError(
                    f"Task resource package file is missing or unsafe: {path.name}."
                )

        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            content_bytes = content_path.read_bytes()
            content = content_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ResourceResolutionError(
                f"Cannot read task resource package '{reference.id}@{reference.version}': {exc}"
            ) from exc

        for field, expected in (
            ("id", reference.id),
            ("type", reference.type),
            ("version", reference.version),
        ):
            if not isinstance(manifest, dict) or manifest.get(field) != expected:
                raise ResourceResolutionError(
                    f"Task resource manifest {field} mismatch for '{reference.id}@{reference.version}'."
                )
        metadata = manifest.get("metadata")
        if not isinstance(metadata, dict) or metadata.get("scope") != "task" or metadata.get("task_id") != task_id:
            raise ResourceResolutionError("Task resource package ownership mismatch.")

        checksum = self._checksum(content_bytes)
        if (
            checksum != reference.checksum.lower()
            or manifest.get("checksum") != checksum
        ):
            raise ResourceResolutionError(
                f"Task resource checksum mismatch for '{reference.id}@{reference.version}'."
            )

        return ResolvedResource(
            manifest=manifest,
            content=content,
            package_path=package,
            content_path=content_path,
            source="task",
        )
