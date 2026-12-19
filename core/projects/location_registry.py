from __future__ import annotations

import hashlib
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from uuid import UUID, uuid4

import yaml

from core.config.loader import ConfigError, load_config, validate_config
from core.projects.location_models import (
    ProjectLocationStatus,
    ProjectLocation,
    ProjectLocationRegistryData,
    ProjectLocationSnapshot,
    RegisteredProject,
)
from core.projects.location_storage import (
    ProjectLocationStorage,
    ProjectLocationStorageError,
)


class ProjectLocationRegistryError(Exception):
    """Base error for project location registry operations."""


class ProjectNotRegisteredError(ProjectLocationRegistryError):
    """The logical project is not registered."""


class ProjectLocationNotFoundError(ProjectLocationRegistryError):
    """The requested checkout is not registered."""


class ProjectLocationAlreadyRegisteredError(ProjectLocationRegistryError):
    """The selected checkout is already registered for this project."""


class ProjectPathAlreadyRegisteredError(ProjectLocationRegistryError):
    """The canonical path is already registered to another location."""


class ProjectManifestError(ProjectLocationRegistryError):
    """The selected directory has an invalid or missing project manifest."""


class ProjectLocationVerificationError(ProjectLocationRegistryError):
    """A registered checkout no longer matches its recorded identity."""


class ProjectRemovalConfirmationRequiredError(ProjectLocationRegistryError):
    """Logical project removal requires explicit confirmation."""


PROJECT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")


def _timestamp() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


class ProjectLocationRegistry:
    """Manage persistent logical projects and their physical checkouts."""

    def __init__(
        self,
        storage: ProjectLocationStorage | None = None,
        registry_dir: str | Path | None = None,
    ):
        if storage is not None and registry_dir is not None:
            raise ValueError("Pass storage or registry_dir, not both.")

        self.storage = storage or ProjectLocationStorage(registry_dir)

    @staticmethod
    def _inspect_path(path: str | Path) -> tuple[Path, Path, dict, str]:
        selected_path = Path(path).expanduser()

        if not selected_path.is_dir():
            raise ProjectManifestError(
                f"Project checkout directory does not exist: {selected_path}"
            )

        try:
            display_path = Path(selected_path.absolute())
            canonical_path = selected_path.resolve(strict=True)
        except OSError as exc:
            raise ProjectManifestError(
                f"Cannot resolve project checkout path '{selected_path}': {exc}"
            ) from exc

        metadata_path = canonical_path / ".frankenstein"
        manifest_path = metadata_path / "project.yaml"

        if metadata_path.is_symlink() or not metadata_path.is_dir():
            raise ProjectManifestError(
                f"Project metadata directory must be a real directory: "
                f"{metadata_path}"
            )

        if manifest_path.is_symlink() or not manifest_path.is_file():
            raise ProjectManifestError(
                f"Project manifest not found: {manifest_path}"
            )

        try:
            raw = manifest_path.read_bytes()
            manifest = load_config(manifest_path, "project")
        except (OSError, ConfigError) as exc:
            raise ProjectManifestError(
                f"Cannot load project manifest '{manifest_path}': {exc}"
            ) from exc

        project_id = manifest.get("id")
        if not isinstance(project_id, str) or not PROJECT_ID_PATTERN.fullmatch(
            project_id
        ):
            raise ProjectManifestError(
                f"Manifest contains an invalid project ID: {project_id!r}"
            )

        fingerprint = hashlib.sha256(raw).hexdigest()
        return display_path, canonical_path, manifest, fingerprint

    @staticmethod
    def _path_key(path: Path) -> str:
        normalized = os.path.normpath(str(path))
        return os.path.normcase(normalized)

    @staticmethod
    def _find_registered_path(
        data: ProjectLocationRegistryData,
        canonical_path: Path,
    ) -> tuple[str, ProjectLocation] | None:
        target = ProjectLocationRegistry._path_key(canonical_path)

        for project_id, project in data.projects.items():
            for location in project.locations:
                if ProjectLocationRegistry._path_key(
                    location.canonical_path
                ) == target:
                    return project_id, location

        return None

    @staticmethod
    def _require_project(
        data: ProjectLocationRegistryData,
        project_id: str,
    ) -> RegisteredProject:
        project = data.projects.get(project_id)
        if project is None:
            raise ProjectNotRegisteredError(
                f"Project '{project_id}' is not registered."
            )
        return project

    def register(
        self,
        path: str | Path,
        make_active: bool = True,
    ) -> ProjectLocation:
        display_path, canonical_path, manifest, fingerprint = (
            self._inspect_path(path)
        )
        project_id = manifest["id"]
        now = _timestamp()
        new_location_id = uuid4()

        location = ProjectLocation(
            location_id=new_location_id,
            display_path=display_path,
            canonical_path=canonical_path,
            registered_at=now,
            last_verified_at=now,
            manifest_sha256=fingerprint,
        )

        def mutate(data: ProjectLocationRegistryData):
            existing_path = self._find_registered_path(data, canonical_path)
            if existing_path is not None:
                existing_project_id, _ = existing_path
                if existing_project_id == project_id:
                    raise ProjectLocationAlreadyRegisteredError(
                        f"Checkout is already registered for project "
                        f"'{project_id}': {canonical_path}"
                    )
                raise ProjectPathAlreadyRegisteredError(
                    f"Path '{canonical_path}' is already registered to "
                    f"project '{existing_project_id}'."
                )

            projects = dict(data.projects)
            existing_project = projects.get(project_id)

            if existing_project is None:
                locations = (location,)
                active_id = new_location_id
            else:
                locations = existing_project.locations + (location,)
                active_id = (
                    new_location_id
                    if make_active
                    else existing_project.active_location_id
                )

            projects[project_id] = RegisteredProject(
                project_id=project_id,
                locations=locations,
                active_location_id=active_id,
            )

            return ProjectLocationRegistryData(
                schema_version=data.schema_version,
                projects=MappingProxyType(projects),
            )

        self.storage.update(mutate)
        return location

    def create_project(
        self,
        path: str | Path,
        manifest: dict,
        roles: dict,
        resource_lock: dict,
        *,
        make_active: bool = True,
    ) -> ProjectLocation:
        """Create project metadata in an existing directory and register it.

        Existing directories and files are never overwritten. If registration
        fails, only metadata created by this operation is rolled back.
        """
        checkout = Path(path).expanduser()

        if not checkout.is_dir():
            raise ProjectManifestError(
                f"Project checkout directory does not exist: {checkout}"
            )

        checkout = checkout.resolve(strict=True)
        metadata_dir = checkout / ".frankenstein"

        if metadata_dir.exists():
            raise ProjectManifestError(
                f"Project metadata already exists: {metadata_dir}"
            )

        if not all(isinstance(item, dict) for item in (manifest, roles, resource_lock)):
            raise ProjectManifestError(
                "Manifest, roles, and resource lock must be dictionaries."
            )

        # Copy caller data so defaults do not mutate their objects.
        manifest_data = dict(manifest)
        roles_data = dict(roles)
        lock_data = dict(resource_lock)

        manifest_data.setdefault("source_root", "..")
        manifest_data.setdefault("roles_file", "roles.yaml")
        manifest_data.setdefault("resource_lock", "resource-lock.yaml")

        if manifest_data["roles_file"] != "roles.yaml":
            raise ProjectManifestError(
                "Project creation currently requires roles_file='roles.yaml'."
            )
        if manifest_data["resource_lock"] != "resource-lock.yaml":
            raise ProjectManifestError(
                "Project creation currently requires resource_lock='resource-lock.yaml'."
            )

        try:
            validate_config(manifest_data, "project")
            validate_config(roles_data, "roles")
            validate_config(lock_data, "resource-lock")
        except ConfigError as exc:
            raise ProjectManifestError(
                f"Project configuration validation failed: {exc}"
            ) from exc

        documents = (
            ("project.yaml", manifest_data),
            ("roles.yaml", roles_data),
            ("resource-lock.yaml", lock_data),
        )

        created_files: list[Path] = []
        metadata_created = False

        try:
            # mkdir without exist_ok prevents racing with an existing metadata dir.
            metadata_dir.mkdir()
            metadata_created = True

            for filename, document in documents:
                target = metadata_dir / filename
                serialized = yaml.safe_dump(
                    document,
                    sort_keys=False,
                    allow_unicode=True,
                )
                # Exclusive creation prevents overwriting any existing file.
                with target.open("x", encoding="utf-8", newline="\n") as file:
                    file.write(serialized)
                created_files.append(target)

            # Reuse the normal loader for path semantics and cross-file checks.
            from core.projects.loader import load_project

            loaded = load_project(checkout)
            if loaded.id != manifest_data["id"]:
                raise ProjectManifestError(
                    "Created project identity does not match its manifest."
                )

            return self.register(checkout, make_active=make_active)

        except Exception:
            # Remove only files and the directory created by this operation.
            for created in reversed(created_files):
                try:
                    created.unlink(missing_ok=True)
                except OSError:
                    pass

            if metadata_created:
                try:
                    metadata_dir.rmdir()
                except OSError:
                    # Preserve anything not created by this operation.
                    pass
            raise

    def remove_project(
        self,
        project_id: str,
        *,
        confirm: bool = False,
    ) -> RegisteredProject:
        """Remove a logical project and its checkout registrations only.

        This never deletes or modifies checkout directories or project data.
        """
        if confirm is not True:
            raise ProjectRemovalConfirmationRequiredError(
                "Removing a logical project requires confirm=True."
            )

        removed_project = []

        def mutate(data: ProjectLocationRegistryData):
            project = self._require_project(data, project_id)
            removed_project.append(project)
            projects = dict(data.projects)
            del projects[project_id]

            return ProjectLocationRegistryData(
                schema_version=data.schema_version,
                projects=MappingProxyType(projects),
            )

        current = self.storage.update(mutate)
        # Return the removed immutable record from the pre-removal snapshot.
        # The mutator captures it while the storage transaction is locked.
        return removed_project[0]

    def get(self, project_id: str) -> RegisteredProject:
        data = self.storage.load()
        return self._require_project(data, project_id)

    def list_projects(self) -> tuple[RegisteredProject, ...]:
        data = self.storage.load()
        return tuple(
            data.projects[key] for key in sorted(data.projects)
        )

    def get_location(
        self,
        project_id: str,
        location_id: UUID,
    ) -> ProjectLocation:
        project = self.get(project_id)
        location = project.get_location(location_id)
        if location is None:
            raise ProjectLocationNotFoundError(
                f"Location '{location_id}' is not registered for "
                f"project '{project_id}'."
            )
        return location

    def get_active_location(self, project_id: str) -> ProjectLocation | None:
        return self.get(project_id).active_location

    def get_snapshot(
        self,
        project_id: str,
        location_id: UUID | None = None,
    ) -> ProjectLocationSnapshot:
        project = self.get(project_id)

        if location_id is None:
            location = project.active_location
            if location is None:
                raise ProjectLocationNotFoundError(
                    f"Project '{project_id}' has no active checkout."
                )
        else:
            location = project.get_location(location_id)
            if location is None:
                raise ProjectLocationNotFoundError(
                    f"Location '{location_id}' is not registered for "
                    f"project '{project_id}'."
                )

        return ProjectLocationSnapshot(
            project_id=project_id,
            location_id=location.location_id,
            display_path=location.display_path,
            canonical_path=location.canonical_path,
        )

    def set_active_location(
        self,
        project_id: str,
        location_id: UUID,
    ) -> RegisteredProject:
        def mutate(data: ProjectLocationRegistryData):
            project = self._require_project(data, project_id)
            if project.get_location(location_id) is None:
                raise ProjectLocationNotFoundError(
                    f"Location '{location_id}' is not registered for "
                    f"project '{project_id}'."
                )

            updated = RegisteredProject(
                project_id=project.project_id,
                locations=project.locations,
                active_location_id=location_id,
            )
            projects = dict(data.projects)
            projects[project_id] = updated

            return ProjectLocationRegistryData(
                schema_version=data.schema_version,
                projects=MappingProxyType(projects),
            )

        return self.storage.update(mutate).projects[project_id]



    def relocate(
        self,
        project_id: str,
        location_id: UUID,
        new_path: str | Path,
    ) -> ProjectLocation:
        initial_location = self.get_location(project_id, location_id)

        display_path, canonical_path, manifest, fingerprint = self._inspect_path(
            new_path
        )

        if manifest["id"] != project_id:
            raise ProjectLocationVerificationError(
                f"Manifest project ID changed from '{project_id}' "
                f"to '{manifest['id']}'."
            )

        now = _timestamp()

        def mutate(data: ProjectLocationRegistryData):
            project = self._require_project(data, project_id)
            old_location = project.get_location(location_id)

            if old_location is None:
                raise ProjectLocationNotFoundError(
                    f"Location '{location_id}' is not registered for "
                    f"project '{project_id}'."
                )

            # Reject relocation if another operation changed this location
            # while the destination checkout was being inspected.
            if (
                old_location.display_path != initial_location.display_path
                or old_location.canonical_path != initial_location.canonical_path
                or old_location.registered_at != initial_location.registered_at
                or old_location.manifest_sha256 != initial_location.manifest_sha256
            ):
                raise ProjectLocationVerificationError(
                    f"Location '{location_id}' changed during relocation; "
                    "retry relocation."
                )

            existing_path = self._find_registered_path(data, canonical_path)

            if existing_path is not None:
                existing_project_id, existing_location_id = existing_path

                if (
                    existing_project_id != project_id
                    or existing_location_id != location_id
                ):
                    raise ProjectPathAlreadyRegisteredError(
                        f"Checkout path '{canonical_path}' is already registered "
                        f"as location '{existing_location_id}' for project "
                        f"'{existing_project_id}'."
                    )

            updated_location = ProjectLocation(
                location_id=old_location.location_id,
                display_path=display_path,
                canonical_path=canonical_path,
                registered_at=old_location.registered_at,
                last_verified_at=now,
                manifest_sha256=fingerprint,
            )

            locations = tuple(
                updated_location if item.location_id == location_id else item
                for item in project.locations
            )

            projects = dict(data.projects)
            projects[project_id] = RegisteredProject(
                project_id=project_id,
                locations=locations,
                active_location_id=project.active_location_id,
            )

            return ProjectLocationRegistryData(
                schema_version=data.schema_version,
                projects=MappingProxyType(projects),
            )

        updated = self.storage.update(mutate)
        return updated.projects[project_id].get_location(location_id)

    def unregister(
        self,
        project_id: str,
        location_id: UUID,
    ) -> RegisteredProject:
        def mutate(data: ProjectLocationRegistryData):
            project = self._require_project(data, project_id)
            if project.get_location(location_id) is None:
                raise ProjectLocationNotFoundError(
                    f"Location '{location_id}' is not registered for "
                    f"project '{project_id}'."
                )

            locations = tuple(
                item for item in project.locations
                if item.location_id != location_id
            )
            active_id = (
                None
                if project.active_location_id == location_id
                else project.active_location_id
            )

            projects = dict(data.projects)
            projects[project_id] = RegisteredProject(
                project_id=project_id,
                locations=locations,
                active_location_id=active_id,
            )

            return ProjectLocationRegistryData(
                schema_version=data.schema_version,
                projects=MappingProxyType(projects),
            )

        return self.storage.update(mutate).projects[project_id]

    def get_location_status(
        self,
        project_id: str,
        location_id: UUID,
    ) -> ProjectLocationStatus:
        """Inspect a checkout without changing its registry record."""

        location = self.get_location(project_id, location_id)
        checkout = location.display_path

        try:
            checkout_info = checkout.stat()
        except FileNotFoundError:
            return ProjectLocationStatus(
                location_id, "missing", "Checkout directory does not exist."
            )
        except PermissionError as exc:
            return ProjectLocationStatus(
                location_id, "inaccessible", str(exc)
            )
        except OSError as exc:
            return ProjectLocationStatus(
                location_id, "inaccessible",
                f"Cannot inspect checkout directory: {exc}",
            )

        import stat

        if not stat.S_ISDIR(checkout_info.st_mode):
            return ProjectLocationStatus(
                location_id, "invalid", "Registered path is not a directory."
            )

        try:
            _, canonical_path, manifest, fingerprint = self._inspect_path(
                checkout
            )
        except ProjectManifestError as exc:
            cause = exc.__cause__
            if isinstance(cause, PermissionError):
                status = "inaccessible"
            elif isinstance(cause, FileNotFoundError):
                status = "invalid"
            elif isinstance(cause, OSError):
                status = "inaccessible"
            else:
                status = "invalid"

            return ProjectLocationStatus(
                location_id, status, str(exc)
            )

        if canonical_path != location.canonical_path:
            return ProjectLocationStatus(
                location_id,
                "invalid",
                "Resolved checkout path differs from the registered path.",
            )

        if manifest["id"] != project_id:
            return ProjectLocationStatus(
                location_id,
                "invalid",
                f"Manifest project ID is '{manifest['id']}', "
                f"expected '{project_id}'.",
            )

        if (
            location.manifest_sha256 is not None
            and fingerprint != location.manifest_sha256
        ):
            return ProjectLocationStatus(
                location_id,
                "invalid",
                "Project manifest fingerprint has changed.",
            )

        return ProjectLocationStatus(
            location_id,
            "available",
            "Checkout and project manifest verified successfully.",
        )

    def verify_location(
        self,
        project_id: str,
        location_id: UUID,
    ) -> ProjectLocation:
        location = self.get_location(project_id, location_id)

        try:
            _, canonical_path, manifest, fingerprint = self._inspect_path(
                location.display_path
            )
        except ProjectManifestError as exc:
            raise ProjectLocationVerificationError(str(exc)) from exc

        if canonical_path != location.canonical_path:
            raise ProjectLocationVerificationError(
                f"Checkout path changed for location '{location_id}'."
            )

        if manifest["id"] != project_id:
            raise ProjectLocationVerificationError(
                f"Manifest project ID changed from '{project_id}' "
                f"to '{manifest['id']}'."
            )

        if (
            location.manifest_sha256 is not None
            and fingerprint != location.manifest_sha256
        ):
            raise ProjectLocationVerificationError(
                f"Manifest fingerprint changed for project '{project_id}' "
                f"at '{canonical_path}'."
            )

        now = _timestamp()

        def mutate(data: ProjectLocationRegistryData):
            project = self._require_project(data, project_id)
            current = project.get_location(location_id)
            if current is None:
                raise ProjectLocationNotFoundError(
                    f"Location '{location_id}' is no longer registered."
                )

            # The filesystem inspection happened outside the storage lock.
            # Reject stale results if the registered checkout changed meanwhile.
            if (
                current.display_path != location.display_path
                or current.canonical_path != location.canonical_path
                or current.registered_at != location.registered_at
                or current.manifest_sha256 != location.manifest_sha256
            ):
                raise ProjectLocationVerificationError(
                    f"Location '{location_id}' changed during verification; "
                    "retry verification."
                )

            refreshed = ProjectLocation(
                location_id=current.location_id,
                display_path=current.display_path,
                canonical_path=current.canonical_path,
                registered_at=current.registered_at,
                last_verified_at=now,
                manifest_sha256=current.manifest_sha256,
            )

            locations = tuple(
                refreshed if item.location_id == location_id else item
                for item in project.locations
            )
            projects = dict(data.projects)
            projects[project_id] = RegisteredProject(
                project_id=project_id,
                locations=locations,
                active_location_id=project.active_location_id,
            )

            return ProjectLocationRegistryData(
                schema_version=data.schema_version,
                projects=MappingProxyType(projects),
            )

        updated = self.storage.update(mutate)
        return updated.projects[project_id].get_location(location_id)
