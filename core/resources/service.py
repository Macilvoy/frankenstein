from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import yaml

from core.projects.loader import load_project
from core.projects.location_registry import ProjectLocationRegistry
from core.resources.catalog import ResourceCatalog
from core.resources.history import ResourceLockHistory, ResourceLockHistoryError
from core.resources.resolver import ResourceResolutionError, ResourceResolver
from core.resources.updates import (
    ResourceRecoveryInspection,
    ResourceUpdateError,
    ResourceUpdateManager,
    ResourceUpdatePlan,
)


class ProjectResourceServiceError(RuntimeError):
    """A registered project's resource lifecycle could not be used safely."""


@dataclass(frozen=True)
class ResourceVersionReference:
    project_id: str
    location_id: UUID
    lock_kind: str
    source: str
    resource_type: str
    resource_id: str
    version: str


@dataclass(frozen=True)
class ResourceRetentionInventory:
    """Read-only reference inventory; never authorizes deletion by itself."""

    complete: bool
    references: tuple[ResourceVersionReference, ...]
    inspected_locations: tuple[tuple[str, UUID], ...]
    problems: tuple[str, ...]

    @property
    def safe_to_prune(self) -> tuple[ResourceVersionReference, ...]:
        # Deliberately empty: installed versions are immutable, and this
        # inventory does not yet account for every possible external consumer.
        return ()


class ProjectResourceService:
    """Resource lifecycle bound to one verified, registered project checkout."""

    def __init__(
        self,
        *,
        project_id: str,
        location_id: UUID,
        checkout_root: Path,
        lock_path: Path,
        builtin_root: Path,
        global_root: Path,
        registry: ProjectLocationRegistry,
    ) -> None:
        self.project_id = project_id
        self.location_id = location_id
        self.checkout_root = checkout_root
        self.lock_path = lock_path
        self.registry = registry
        self.resolver = ResourceResolver(
            builtin_root=builtin_root,
            global_root=global_root,
            project_root=checkout_root / ".frankenstein" / "resources",
        )
        self.catalog = ResourceCatalog(
            builtin_root=builtin_root,
            global_root=global_root,
            project_root=checkout_root / ".frankenstein" / "resources",
        )
        self.updates = ResourceUpdateManager(
            catalog=self.catalog,
            resolver=self.resolver,
        )

    @classmethod
    def for_registered_project(
        cls,
        project_id: str,
        *,
        builtin_root: str | Path,
        global_root: str | Path,
        registry: ProjectLocationRegistry,
        location_id: UUID | None = None,
    ) -> "ProjectResourceService":
        snapshot = registry.get_snapshot(project_id, location_id)
        try:
            verified = registry.verify_location(project_id, snapshot.location_id)
            checkout = verified.canonical_path.resolve(strict=True)
            checkout.relative_to(snapshot.canonical_path.resolve(strict=True))
            config = load_project(checkout)
        except Exception as exc:
            raise ProjectResourceServiceError(
                f"Registered checkout could not be verified and loaded: {exc}"
            ) from exc

        config_dir = checkout / ".frankenstein"
        lock_name = config.manifest.get("resource_lock", "resource-lock.yaml")
        candidate = Path(lock_name)
        if candidate.is_absolute():
            raise ProjectResourceServiceError("Project resource lock path must be relative.")
        lock_path = (config_dir / candidate).resolve()
        try:
            lock_path.relative_to(config_dir.resolve())
        except ValueError as exc:
            raise ProjectResourceServiceError(
                "Project resource lock path escapes .frankenstein."
            ) from exc
        if not lock_path.is_file() or lock_path.is_symlink():
            raise ProjectResourceServiceError("Project resource lock is missing or unsafe.")

        return cls(
            project_id=project_id,
            location_id=snapshot.location_id,
            checkout_root=checkout,
            lock_path=lock_path,
            builtin_root=Path(builtin_root).resolve(),
            global_root=Path(global_root).resolve(),
            registry=registry,
        )

    def _verify_pin(self) -> None:
        """Recheck location identity before every state-changing operation."""
        try:
            current = self.registry.verify_location(self.project_id, self.location_id)
            if current.canonical_path.resolve(strict=True) != self.checkout_root:
                raise ProjectResourceServiceError(
                    "Registered checkout path changed after service creation."
                )
            config = load_project(self.checkout_root)
            expected = (self.checkout_root / ".frankenstein" / config.manifest.get(
                "resource_lock", "resource-lock.yaml"
            )).resolve()
            if expected != self.lock_path:
                raise ProjectResourceServiceError(
                    "Project resource lock configuration changed after service creation."
                )
        except ProjectResourceServiceError:
            raise
        except Exception as exc:
            raise ProjectResourceServiceError(
                f"Registered checkout verification failed: {exc}"
            ) from exc

    def preview_update(
        self, resource_id: str, target_version: str, source: str | None = None
    ) -> ResourceUpdatePlan:
        self._verify_pin()
        return self.updates.preview_update(
            self.lock_path, resource_id, target_version, source
        )

    def activate_plan(self, plan: ResourceUpdatePlan) -> str:
        self._verify_pin()
        return self.updates.activate_plan(self.lock_path, plan)

    def rollback(self, history_id: str) -> str:
        self._verify_pin()
        return self.updates.rollback(self.lock_path, history_id)

    def list_history(self):
        self._verify_pin()
        return self.updates.list_history(self.lock_path)

    def inspect_recovery(self) -> tuple[ResourceRecoveryInspection, ...]:
        self._verify_pin()
        return self.updates.inspect_recovery(self.lock_path)

    def reconcile_recovery(self, history_id: str, action: str):
        self._verify_pin()
        return self.updates.reconcile_recovery(self.lock_path, history_id, action)

    @staticmethod
    def _read_lock_references(
        raw: bytes,
        *,
        project_id: str,
        location_id: UUID,
        lock_kind: str,
    ) -> list[ResourceVersionReference]:
        try:
            value = yaml.safe_load(raw.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ProjectResourceServiceError(f"Cannot parse {lock_kind} snapshot: {exc}") from exc
        if not isinstance(value, dict) or not isinstance(value.get("resources"), list):
            raise ProjectResourceServiceError(f"{lock_kind} snapshot has an invalid resource lock shape.")
        result = []
        for entry in value["resources"]:
            if not isinstance(entry, dict):
                raise ProjectResourceServiceError(f"{lock_kind} contains a malformed resource entry.")
            if entry.get("enabled", True) is False:
                continue
            fields = (entry.get("source"), entry.get("type"), entry.get("id"), entry.get("version"))
            if not all(isinstance(item, str) and item for item in fields):
                raise ProjectResourceServiceError(f"{lock_kind} contains an incomplete resource reference.")
            source, resource_type, resource_id, version = fields
            result.append(ResourceVersionReference(
                project_id, location_id, lock_kind,
                source, resource_type, resource_id, version,
            ))
        return result

    @classmethod
    def retention_inventory(
        cls,
        *,
        registry: ProjectLocationRegistry,
    ) -> ResourceRetentionInventory:
        """Inspect all registered checkouts, active locks, and both history snapshots.

        Any inaccessible checkout or malformed history makes the inventory
        incomplete. No version is ever marked safe to prune.
        """
        references: list[ResourceVersionReference] = []
        inspected: list[tuple[str, UUID]] = []
        problems: list[str] = []
        try:
            projects = registry.list_projects()
        except Exception as exc:
            return ResourceRetentionInventory(False, (), (), (f"Cannot enumerate projects: {exc}",))

        for project in projects:
            for location in project.locations:
                identity = (project.project_id, location.location_id)
                try:
                    status = registry.get_location_status(*identity)
                    if status.status != "available":
                        raise ProjectResourceServiceError(
                            f"Checkout status is {status.status}: {status.reason}"
                        )
                    registered_location = registry.get_location(*identity)
                    checkout = registered_location.canonical_path.resolve(strict=True)
                    config = load_project(checkout)
                    config_dir = checkout / ".frankenstein"
                    lock_candidate = Path(config.manifest.get("resource_lock", "resource-lock.yaml"))
                    if lock_candidate.is_absolute():
                        raise ProjectResourceServiceError("Resource lock path is absolute.")
                    lock_path = (config_dir / lock_candidate).resolve()
                    lock_path.relative_to(config_dir.resolve())
                    if lock_path.is_symlink() or not lock_path.is_file():
                        raise ProjectResourceServiceError("Resource lock is missing or unsafe.")
                    references.extend(cls._read_lock_references(
                        lock_path.read_bytes(), project_id=project.project_id,
                        location_id=location.location_id, lock_kind="current",
                    ))

                    history = ResourceLockHistory(ResourceUpdateManager._history_root(lock_path))
                    for entry in history.list_entries():
                        for side in (False, True):
                            snapshot = history.read_snapshot(entry.history_id, after=side)
                            references.extend(cls._read_lock_references(
                                snapshot, project_id=project.project_id,
                                location_id=location.location_id,
                                lock_kind=f"history:{entry.history_id}:{'after' if side else 'before'}",
                            ))
                    inspected.append(identity)
                except Exception as exc:
                    problems.append(
                        f"{project.project_id}/{location.location_id}: {type(exc).__name__}: {exc}"
                    )

        # De-duplicate without losing provenance: identical references from
        # different snapshots are meaningful and retained for auditability.
        return ResourceRetentionInventory(
            complete=not problems,
            references=tuple(references),
            inspected_locations=tuple(inspected),
            problems=tuple(problems),
        )
