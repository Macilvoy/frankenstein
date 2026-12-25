from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import yaml

from core.projects.loader import load_project
from core.projects.location_registry import ProjectLocationRegistry
from core.resources.catalog import ResourceCatalog
from core.resources.history import (
    ResourceLockHistory,
    ResourceLockHistoryEntry,
    ResourceLockHistoryError,
)
from core.resources.resolver import ResourceResolver
from core.orchestrator.models import TaskResourceReference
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
class TaskResourceVersionReference:
    task_id: str
    resource_type: str
    resource_id: str
    version: str
    checksum: str


@dataclass(frozen=True)
class ResourceRetentionInventory:
    """Read-only reference inventory; never authorizes deletion by itself."""

    complete: bool
    references: tuple[ResourceVersionReference, ...]
    inspected_locations: tuple[tuple[str, UUID], ...]
    problems: tuple[str, ...]
    task_references: tuple[TaskResourceVersionReference, ...] = ()
    unreferenced_task_packages: tuple[TaskResourceVersionReference, ...] = ()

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
        self.registry = registry

        # Enforce the registration boundary here, not only in the factory.
        # This prevents callers from bypassing checkout identity validation
        # by constructing the service directly.
        try:
            status = registry.get_location_status(project_id, location_id)
            if status.status != "available":
                raise ProjectResourceServiceError(
                    f"Registered checkout is not available: {status.status}: "
                    f"{status.reason}"
                )

            registered = registry.get_location(project_id, location_id)
            canonical_checkout = Path(checkout_root).resolve(strict=True)
            registered_checkout = registered.canonical_path.resolve(strict=True)
            if canonical_checkout != registered_checkout:
                raise ProjectResourceServiceError(
                    "Supplied checkout does not match the registered location."
                )

            config = load_project(canonical_checkout)
            if config.manifest.get("id") != project_id:
                raise ProjectResourceServiceError(
                    "Checkout manifest project ID does not match the requested project."
                )

            configured_lock = config.manifest.get(
                "resource_lock", "resource-lock.yaml"
            )
            expected_lock = self._validated_lock_path(
                canonical_checkout / ".frankenstein",
                configured_lock,
            )
            supplied_lock = Path(lock_path).resolve(strict=True)
            if supplied_lock != expected_lock:
                raise ProjectResourceServiceError(
                    "Supplied resource lock does not match the project manifest."
                )
        except ProjectResourceServiceError:
            raise
        except Exception as exc:
            raise ProjectResourceServiceError(
                f"Registered checkout could not be verified: {exc}"
            ) from exc

        self.checkout_root = canonical_checkout
        self.lock_path = expected_lock

        # Builtin and global roots are trusted application configuration.
        # Resolve them once to canonical paths; unlike project-controlled
        # lock paths, symlinks here are permitted by the trust model.
        builtin_root = Path(builtin_root).resolve(strict=True)
        global_root = Path(global_root).resolve(strict=True)

        self.resolver = ResourceResolver(
            builtin_root=builtin_root,
            global_root=global_root,
            project_root=canonical_checkout / ".frankenstein" / "resources",
        )
        self.catalog = ResourceCatalog(
            builtin_root=builtin_root,
            global_root=global_root,
            project_root=canonical_checkout / ".frankenstein" / "resources",
        )
        self.updates = ResourceUpdateManager(
            catalog=self.catalog,
            resolver=self.resolver,
        )

    @staticmethod
    def _validated_lock_path(config_dir: Path, lock_name: str | Path) -> Path:
        """Resolve a project lock path while rejecting symlink components."""
        config_dir = Path(config_dir)

        if config_dir.is_symlink() or not config_dir.is_dir():
            raise ProjectResourceServiceError(
                "Project metadata directory is missing or unsafe."
            )

        candidate = Path(lock_name)
        if candidate.is_absolute() or not candidate.parts:
            raise ProjectResourceServiceError(
                "Project resource lock path must be relative."
            )
        if any(part in {"..", ""} for part in candidate.parts):
            raise ProjectResourceServiceError(
                "Project resource lock path contains an unsafe component."
            )

        current = config_dir
        for index, part in enumerate(candidate.parts):
            current = current / part
            if current.is_symlink():
                raise ProjectResourceServiceError(
                    "Project resource lock path contains a symlink."
                )
            if index < len(candidate.parts) - 1 and not current.is_dir():
                raise ProjectResourceServiceError(
                    "Project resource lock parent directory is missing."
                )

        try:
            canonical_config = config_dir.resolve(strict=True)
            canonical_lock = current.resolve(strict=True)
            canonical_lock.relative_to(canonical_config)
        except (OSError, ValueError) as exc:
            raise ProjectResourceServiceError(
                "Project resource lock path is missing or escapes .frankenstein."
            ) from exc

        if not canonical_lock.is_file():
            raise ProjectResourceServiceError(
                "Project resource lock is not a regular file."
            )

        return canonical_lock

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
            registered = registry.get_location(
                project_id, snapshot.location_id
            )
            checkout = registered.canonical_path.resolve(strict=True)
            config = load_project(checkout)
            lock_path = cls._validated_lock_path(
                checkout / ".frankenstein",
                config.manifest.get("resource_lock", "resource-lock.yaml"),
            )
        except ProjectResourceServiceError:
            raise
        except Exception as exc:
            raise ProjectResourceServiceError(
                f"Registered checkout could not be verified and loaded: {exc}"
            ) from exc

        return cls(
            project_id=project_id,
            location_id=snapshot.location_id,
            checkout_root=checkout,
            lock_path=lock_path,
            builtin_root=Path(builtin_root),
            global_root=Path(global_root),
            registry=registry,
        )

    def _verify_pin(self) -> None:
        """Recheck registered checkout identity without mutating the registry."""
        try:
            status = self.registry.get_location_status(
                self.project_id, self.location_id
            )
            if status.status != "available":
                raise ProjectResourceServiceError(
                    f"Registered checkout is not available: {status.status}: "
                    f"{status.reason}"
                )

            current = self.registry.get_location(
                self.project_id, self.location_id
            )
            if current.canonical_path.resolve(strict=True) != self.checkout_root:
                raise ProjectResourceServiceError(
                    "Registered checkout path changed after service creation."
                )

            config = load_project(self.checkout_root)
            expected = self._validated_lock_path(
                self.checkout_root / ".frankenstein",
                config.manifest.get("resource_lock", "resource-lock.yaml"),
            )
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

    def list_history(self) -> tuple[ResourceLockHistoryEntry, ...]:
        self._verify_pin()
        return self.updates.list_history(self.lock_path)

    def inspect_recovery(self) -> tuple[ResourceRecoveryInspection, ...]:
        self._verify_pin()
        return self.updates.inspect_recovery(self.lock_path)

    def reconcile_recovery(
        self, history_id: str, action: str
    ) -> ResourceLockHistoryEntry:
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
        task_repository=None,
        task_resource_store=None,
    ) -> ResourceRetentionInventory:
        """Inspect all registered checkouts, active locks, and both history snapshots.

        Any inaccessible checkout, pending transition directory, malformed
        lock, invalid history snapshot, or unavailable task-reference source
        makes the inventory incomplete. When task repository and store are
        supplied together, every persisted task pin is resolved and verified.
        No version is ever marked safe to prune.
        """
        references: list[ResourceVersionReference] = []
        inspected: list[tuple[str, UUID]] = []
        problems: list[str] = []
        task_references: list[TaskResourceVersionReference] = []
        unreferenced_task_packages: list[TaskResourceVersionReference] = []
        if (task_repository is None) != (task_resource_store is None):
            problems.append(
                "Task resource inventory requires both task_repository and task_resource_store."
            )
        elif task_repository is not None:
            try:
                task_rows = task_repository.list_task_resource_references()
                persisted_pins = []
                for task_id, pins in task_rows:
                    for pin in pins:
                        if not isinstance(pin, TaskResourceReference):
                            raise TypeError("Task repository returned an invalid resource pin.")
                        persisted_pins.append((task_id, pin))
                        task_resource_store.resolve(task_id, pin)
                        task_references.append(TaskResourceVersionReference(
                            task_id=task_id,
                            resource_type=pin.type,
                            resource_id=pin.id,
                            version=pin.version,
                            checksum=pin.checksum,
                        ))
                orphaned, store_problems = task_resource_store.scan_inventory(
                    tuple(persisted_pins)
                )
                for task_id, pin in orphaned:
                    task_references_orphan = TaskResourceVersionReference(
                        task_id=task_id,
                        resource_type=pin.type,
                        resource_id=pin.id,
                        version=pin.version,
                        checksum=pin.checksum,
                    )
                    unreferenced_task_packages.append(task_references_orphan)
                problems.extend(
                    f"Task resource store inventory: {problem}"
                    for problem in store_problems
                )
            except Exception as exc:
                problems.append(
                    f"Task resource inventory failed: {type(exc).__name__}: {exc}"
                )
        try:
            projects = registry.list_projects()
        except Exception as exc:
            return ResourceRetentionInventory(
                False, (), (), (f"Cannot enumerate projects: {exc}",),
                tuple(task_references),
            )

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
                    lock_path = cls._validated_lock_path(
                        config_dir,
                        config.manifest.get("resource_lock", "resource-lock.yaml"),
                    )
                    # Match the lock used by activation, rollback, and
                    # recovery so this report cannot combine pre/post-transition
                    # state from different filesystem moments.
                    with ResourceUpdateManager._transition_lock(lock_path):
                        references.extend(cls._read_lock_references(
                            lock_path.read_bytes(), project_id=project.project_id,
                            location_id=location.location_id, lock_kind="current",
                        ))

                        history_root = ResourceUpdateManager._history_root(lock_path)
                        if history_root.is_symlink():
                            raise ProjectResourceServiceError(
                                "Resource lock history root must not be a symlink."
                            )
                        if history_root.exists():
                            pending = tuple(history_root.glob(".pending-*"))
                            if pending:
                                raise ProjectResourceServiceError(
                                    "Resource lock history contains unresolved pending "
                                    "transition directories."
                                )

                        history = ResourceLockHistory(history_root)
                        entries = history.list_entries()
                        by_id = {entry.history_id: entry for entry in entries}
                        if len(by_id) != len(entries):
                            raise ProjectResourceServiceError(
                                "Resource lock history contains duplicate identities."
                            )
                        for entry in entries:
                            if entry.parent_history_id == entry.history_id:
                                raise ProjectResourceServiceError(
                                    f"Resource lock history entry {entry.history_id} "
                                    "references itself as parent."
                                )
                            if entry.parent_history_id is not None:
                                parent = by_id.get(entry.parent_history_id)
                                if parent is None:
                                    raise ProjectResourceServiceError(
                                        f"Resource lock history entry {entry.history_id} "
                                        "references a missing parent."
                                    )
                                if parent.status != "committed":
                                    raise ProjectResourceServiceError(
                                        f"Resource lock history entry {entry.history_id} "
                                        "references a non-committed parent."
                                    )

                        children_by_parent: dict[str, list[str]] = {}
                        parent_counts = {entry.history_id: 0 for entry in entries}
                        for entry in entries:
                            if entry.parent_history_id is not None:
                                children_by_parent.setdefault(
                                    entry.parent_history_id, []
                                ).append(entry.history_id)
                                parent_counts[entry.history_id] += 1

                        ready = [
                            history_id
                            for history_id, parent_count in parent_counts.items()
                            if parent_count == 0
                        ]
                        visited_history = 0
                        while ready:
                            history_id = ready.pop()
                            visited_history += 1
                            for child_id in children_by_parent.get(history_id, ()):
                                parent_counts[child_id] -= 1
                                if parent_counts[child_id] == 0:
                                    ready.append(child_id)
                        if visited_history != len(entries):
                            raise ProjectResourceServiceError(
                                "Resource lock history contains a provenance cycle."
                            )

                        for entry in entries:
                            if entry.status == "prepared":
                                raise ProjectResourceServiceError(
                                    f"Resource lock history entry {entry.history_id} "
                                    "has an unresolved prepared transition."
                                )
                            if entry.parent_history_id is not None:
                                parent = by_id.get(entry.parent_history_id)
                                if parent is None:
                                    raise ProjectResourceServiceError(
                                        f"Resource lock history entry {entry.history_id} "
                                        "references a missing parent."
                                    )
                                if parent.status != "committed":
                                    raise ProjectResourceServiceError(
                                        f"Resource lock history entry {entry.history_id} "
                                        "references a non-committed parent."
                                    )
                                if parent.after_sha256 != entry.before_sha256:
                                    raise ProjectResourceServiceError(
                                        f"Resource lock history provenance is discontinuous "
                                        f"between {parent.history_id} and {entry.history_id}."
                                    )
                            if entry.parent_history_id == entry.history_id:
                                raise ProjectResourceServiceError(
                                    f"Resource lock history entry {entry.history_id} "
                                    "references itself as parent."
                                )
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
            task_references=tuple(task_references),
            unreferenced_task_packages=tuple(unreferenced_task_packages),
        )
