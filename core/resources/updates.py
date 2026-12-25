from __future__ import annotations

from contextlib import contextmanager
from typing import Iterator

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from core.resources.catalog import ResourceCatalog
from core.resources.history import (
    ResourceLockHistory,
    ResourceLockHistoryEntry,
    ResourceLockHistoryError,
)
from core.resources.composition import (
    ResourceCompositionError,
    compose_resources,
)
from core.resources.resolver import (
    ResourceResolutionError,
    ResourceResolver,
    TYPE_DIRECTORIES,
)


class ResourceUpdateError(ValueError):
    """Raised when an update preview cannot be constructed."""


@dataclass(frozen=True)
class ResourceUpdateChange:
    resource_id: str
    change_type: str
    current_version: str | None
    target_version: str | None
    source: str
    reason: str


@dataclass(frozen=True)
class ResourceRecoveryInspection:
    """Read-only classification of an unresolved resource lock transition."""

    history_id: str
    timestamp: str
    operation: str
    parent_history_id: str | None
    before_sha256: str
    after_sha256: str
    current_sha256: str
    classification: str
    available_actions: tuple[str, ...]


@dataclass(frozen=True)
class ResourceUpdatePlan:
    resource_id: str
    changes: tuple[ResourceUpdateChange, ...]
    original_lock_sha256: str
    _proposed_lock_json: str = field(repr=False)
    valid: bool = True
    validation_errors: tuple[str, ...] = ()

    @property
    def proposed_lock(self) -> dict[str, Any]:
        """Return an independent copy of the proposed lock."""
        return json.loads(self._proposed_lock_json)


class ResourceUpdateManager:
    """Create read-only, fully validated resource update previews."""

    def __init__(
        self,
        *,
        catalog: ResourceCatalog,
        resolver: ResourceResolver,
    ):
        self.catalog = catalog
        self.resolver = resolver

    @staticmethod
    def _fingerprint(raw_lock: bytes) -> str:
        return hashlib.sha256(raw_lock).hexdigest()

    @staticmethod
    def _canonical_lock(lock_config: dict[str, Any]) -> str:
        return json.dumps(
            lock_config,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )

    @staticmethod
    def _dependency_map(manifest: dict[str, Any]) -> dict[str, str]:
        return {
            item["id"]: item["version"]
            for item in manifest.get("dependencies", [])
        }

    def preview_update(
        self,
        lock_path: str | Path,
        resource_id: str,
        target_version: str,
        source: str | None = None,
    ) -> ResourceUpdatePlan:
        """Build a read-only update plan from the actual configured lock file."""
        lock_path = Path(lock_path)

        try:
            raw_lock = lock_path.read_bytes()
        except OSError as exc:
            raise ResourceUpdateError(
                f"Cannot read resource lock '{lock_path}': {exc}"
            ) from exc

        fingerprint = self._fingerprint(raw_lock)

        try:
            lock_config = yaml.safe_load(raw_lock.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ResourceUpdateError(
                f"Cannot parse resource lock '{lock_path}': {exc}"
            ) from exc

        if not isinstance(lock_config, dict):
            raise ResourceUpdateError("Resource lock must contain an object.")

        entries = lock_config.get("resources")
        if not isinstance(entries, list):
            raise ResourceUpdateError(
                "Resource lock must contain a resources list."
            )

        matches = [
            entry for entry in entries
            if isinstance(entry, dict) and entry.get("id") == resource_id
        ]
        if not matches:
            installed_versions = []

            try:
                for resource_type in TYPE_DIRECTORIES:
                    for installed_source in ("builtin", "global", "project"):
                        installed_versions.extend(
                            self.catalog.list_versions(
                                resource_id,
                                resource_type,
                                installed_source,
                            )
                        )
            except ResourceResolutionError as exc:
                raise ResourceUpdateError(
                    f"Cannot inspect installed resource '{resource_id}': {exc}"
                ) from exc

            if not installed_versions:
                raise ResourceUpdateError(
                    f"Resource '{resource_id}' not found in installed resource stores."
                )

        if len(matches) != 1:
            raise ResourceUpdateError(
                f"Expected exactly one lock entry for '{resource_id}', "
                f"found {len(matches)}."
            )

        current_entry = matches[0]
        current_version = current_entry.get("version")
        current_source = current_entry.get("source")
        resource_type = current_entry.get("type")

        if current_entry.get("enabled", True) is not True:
            raise ResourceUpdateError(
                f"Resource '{resource_id}' is disabled and cannot be updated."
            )

        target_source = source or current_source

        changes: list[ResourceUpdateChange] = []
        errors: list[str] = []

        if target_version == current_version and target_source == current_source:
            raise ResourceUpdateError(
                f"Resource '{resource_id}' is already locked to "
                f"{current_version} from {current_source}."
            )

        proposed_lock = json.loads(json.dumps(lock_config))

        try:
            installed = self.catalog.inspect(
                resource_id,
                resource_type,
                target_version,
                target_source,
            )
            target_resource = self.resolver.resolve({
                "id": resource_id,
                "type": resource_type,
                "version": target_version,
                "source": target_source,
            })

            if target_resource is None:
                raise ResourceResolutionError(
                    f"Target resource '{resource_id}@{target_version}' is disabled."
                )

        except (ResourceResolutionError, ValueError) as exc:
            errors.append(str(exc))
            target_resource = None
            installed = None

        if target_resource is not None and installed is not None:
            try:
                current_resource = self.resolver.resolve(current_entry)
            except ResourceResolutionError as exc:
                current_resource = None
                errors.append(
                    f"Cannot inspect current resource: {exc}"
                )

            if current_resource is not None:
                old_dependencies = self._dependency_map(
                    current_resource.manifest
                )
                new_dependencies = self._dependency_map(
                    target_resource.manifest
                )

                for dependency_id in sorted(
                    set(old_dependencies) | set(new_dependencies)
                ):
                    old_version = old_dependencies.get(dependency_id)
                    new_version = new_dependencies.get(dependency_id)

                    if old_version == new_version:
                        continue

                    changes.append(ResourceUpdateChange(
                        resource_id=dependency_id,
                        change_type=(
                            "dependency_added" if old_version is None
                            else "dependency_removed" if new_version is None
                            else "dependency_version_changed"
                        ),
                        current_version=old_version,
                        target_version=new_version,
                        source="unchanged",
                        reason=(
                            f"Dependency requirements changed in "
                            f"{resource_id}@{target_version}."
                        ),
                    ))

                changes.append(ResourceUpdateChange(
                    resource_id=resource_id,
                    change_type="resource_update",
                    current_version=current_version,
                    target_version=target_version,
                    source=target_source,
                    reason="Explicitly requested resource version update.",
                ))

                target_entry = next(
                    entry for entry in proposed_lock["resources"]
                    if entry["id"] == resource_id
                )
                target_entry["version"] = target_version
                target_entry["source"] = target_source
                target_entry["checksum"] = installed.checksum

                try:
                    proposed_resources = self.resolver.resolve_all(
                        proposed_lock
                    )
                    composition = compose_resources(proposed_resources)

                    # Explicitly evaluate the composition tree.
                    _ = composition.layers

                except (
                    ResourceResolutionError,
                    ResourceCompositionError,
                ) as exc:
                    errors.append(str(exc))

        return ResourceUpdatePlan(
            resource_id=resource_id,
            changes=tuple(changes),
            original_lock_sha256=fingerprint,
            _proposed_lock_json=self._canonical_lock(proposed_lock),
            valid=not errors,
            validation_errors=tuple(errors),
        )

    @staticmethod
    def _history_root(lock_path: str | Path) -> Path:
        """Return the project-local resource lock history directory."""
        lock_path = Path(lock_path)
        metadata_dir = (
            lock_path.parent
            if lock_path.parent.name == ".frankenstein"
            else lock_path.parent / ".frankenstein"
        )
        return metadata_dir / "history" / "resource-lock"

    def list_history(
        self,
        lock_path: str | Path,
    ) -> tuple[ResourceLockHistoryEntry, ...]:
        """List validated resource lock history entries."""
        history = ResourceLockHistory(self._history_root(lock_path))
        return history.list_entries()


    def inspect_recovery(
        self,
        lock_path: str | Path,
    ) -> tuple[ResourceRecoveryInspection, ...]:
        """Inspect unresolved transitions without modifying project files."""
        lock_path = Path(lock_path)

        with self._transition_lock(lock_path):
            try:
                current_bytes = lock_path.read_bytes()
                current_hash = self._fingerprint(current_bytes)
                history = ResourceLockHistory(self._history_root(lock_path))
                entries = history.list_entries()
                inspections = []

                for entry in entries:
                    if entry.status != "prepared":
                        continue

                    before = history.read_snapshot(
                        entry.history_id,
                        after=False,
                    )
                    after = history.read_snapshot(
                        entry.history_id,
                        after=True,
                    )

                    before_hash = self._fingerprint(before)
                    after_hash = self._fingerprint(after)

                    if before_hash == after_hash:
                        classification = "ambiguous"
                        actions = ()
                    elif current_hash == after_hash:
                        classification = "applied_uncommitted"
                        actions = ("finalize",)
                    elif current_hash == before_hash:
                        classification = "not_applied"
                        actions = ("abandon",)
                    else:
                        classification = "diverged"
                        actions = ()

                    inspections.append(ResourceRecoveryInspection(
                        history_id=entry.history_id,
                        timestamp=entry.timestamp,
                        operation=entry.operation,
                        parent_history_id=entry.parent_history_id,
                        before_sha256=before_hash,
                        after_sha256=after_hash,
                        current_sha256=current_hash,
                        classification=classification,
                        available_actions=actions,
                    ))

                return tuple(inspections)

            except ResourceUpdateError:
                raise
            except (
                ResourceLockHistoryError,
                OSError,
                ValueError,
            ) as exc:
                raise ResourceUpdateError(
                    f"Cannot inspect resource lock recovery state: {exc}"
                ) from exc


    def reconcile_recovery(
        self,
        lock_path: str | Path,
        history_id: str,
        action: str,
    ) -> ResourceLockHistoryEntry:
        """Explicitly finalize or abandon a verified interrupted transition."""
        if action not in {"finalize", "abandon"}:
            raise ResourceUpdateError(
                "Recovery action must be 'finalize' or 'abandon'."
            )

        lock_path = Path(lock_path)

        with self._transition_lock(lock_path):
            try:
                history = ResourceLockHistory(
                    self._history_root(lock_path)
                )
                entry = history.get_entry(history_id)

                current_bytes = lock_path.read_bytes()
                current_hash = self._fingerprint(current_bytes)

                before = history.read_snapshot(
                    history_id,
                    after=False,
                )
                after = history.read_snapshot(
                    history_id,
                    after=True,
                )

                before_hash = self._fingerprint(before)
                after_hash = self._fingerprint(after)

                if before_hash == after_hash:
                    raise ResourceUpdateError(
                        "Recovery is ambiguous because the before and "
                        "after snapshots are identical."
                    )

                if entry.status == "committed":
                    if action == "finalize" and current_hash == after_hash:
                        return entry
                    raise ResourceUpdateError(
                        "History entry is already committed or the active "
                        "lock no longer matches its committed snapshot."
                    )

                if entry.status == "abandoned":
                    if action == "abandon" and current_hash == before_hash:
                        return entry
                    raise ResourceUpdateError(
                        "History entry is already abandoned or the active "
                        "lock no longer matches its original snapshot."
                    )

                if current_hash not in {before_hash, after_hash}:
                    raise ResourceUpdateError(
                        "Active resource lock has diverged from both "
                        "history snapshots; recovery was not changed."
                    )

                if action == "finalize":
                    if current_hash != after_hash:
                        raise ResourceUpdateError(
                            "Cannot finalize: active resource lock does "
                            "not match the recorded after snapshot."
                        )
                    return history.mark_committed(history_id)

                if current_hash != before_hash:
                    raise ResourceUpdateError(
                        "Cannot abandon: active resource lock does "
                        "not match the recorded before snapshot."
                    )

                return history.mark_abandoned(history_id)

            except ResourceUpdateError:
                raise
            except (
                ResourceLockHistoryError,
                OSError,
                ValueError,
            ) as exc:
                raise ResourceUpdateError(
                    f"Cannot reconcile resource lock recovery: {exc}"
                ) from exc

    @staticmethod
    @contextmanager
    def _transition_lock(lock_path: str | Path) -> Iterator[None]:
        """Serialize resource lock transitions across processes."""
        lock_path = Path(lock_path)
        lock_file_path = lock_path.with_name(
            f".{lock_path.name}.frankenstein.lock"
        )

        if lock_path.is_symlink() or lock_path.parent.is_symlink():
            raise ResourceUpdateError(
                "Resource lock path and parent must not be symlinks."
            )

        if lock_file_path.is_symlink():
            raise ResourceUpdateError(
                "Resource transition lock file must not be a symlink."
            )

        with lock_file_path.open("a+b") as lock_file:
            if os.name == "nt":
                import msvcrt
                import time

                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\\0")
                    lock_file.flush()

                # LK_LOCK gives up after a bounded number of retries on
                # Windows and raises PermissionError under ordinary
                # contention. Retry non-blocking acquisition instead so
                # concurrent callers serialize for as long as the owner
                # legitimately holds the transition lock.
                deadline = time.monotonic() + 60.0
                while True:
                    lock_file.seek(0)
                    try:
                        msvcrt.locking(
                            lock_file.fileno(), msvcrt.LK_NBLCK, 1
                        )
                        break
                    except PermissionError:
                        if time.monotonic() >= deadline:
                            raise ResourceUpdateError(
                                "Timed out waiting for the resource "
                                "transition lock after 60 seconds."
                            )
                        time.sleep(0.05)

                try:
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

    def rollback(
        self,
        lock_path: str | Path,
        history_id: str,
    ) -> str:
        """Restore a committed historical lock state under an exclusive lock."""
        with self._transition_lock(lock_path):
            return self._rollback_locked(lock_path, history_id)

    def activate_plan(
        self,
        lock_path: str | Path,
        plan: ResourceUpdatePlan,
    ) -> str:
        """Activate an update plan under an exclusive cross-process lock."""
        with self._transition_lock(lock_path):
            return self._activate_plan_locked(lock_path, plan)

    def _rollback_locked(
        self,
        lock_path: str | Path,
        history_id: str,
    ) -> str:
        """Restore a committed historical lock state as a new transition."""
        lock_path = Path(lock_path)
        history = ResourceLockHistory(self._history_root(lock_path))

        try:
            entry = history.get_entry(history_id)
            if entry.status != "committed":
                raise ResourceUpdateError(
                    f"History entry '{history_id}' is not committed; "
                    "prepared transitions cannot be rollback targets."
                )

            current_bytes = lock_path.read_bytes()
            target_bytes = history.read_snapshot(history_id, after=False)
            recorded_after = history.read_snapshot(history_id, after=True)

        except ResourceUpdateError:
            raise
        except (ResourceLockHistoryError, OSError, ValueError) as exc:
            raise ResourceUpdateError(
                f"Cannot inspect rollback history or active lock: {exc}"
            ) from exc

        if self._fingerprint(current_bytes) != entry.after_sha256:
            raise ResourceUpdateError(
                "The active resource lock no longer matches the selected "
                "history entry's resulting state. Rollback refused to "
                "avoid overwriting newer changes."
            )

        if self._fingerprint(recorded_after) != entry.after_sha256:
            raise ResourceUpdateError(
                "The selected history entry's resulting snapshot is invalid."
            )

        try:
            target_lock = yaml.safe_load(target_bytes.decode("utf-8"))
        except (UnicodeDecodeError, yaml.YAMLError) as exc:
            raise ResourceUpdateError(
                f"Historical resource lock cannot be parsed: {exc}"
            ) from exc

        if not isinstance(target_lock, dict):
            raise ResourceUpdateError(
                "Historical resource lock must contain an object."
            )

        try:
            resolved = self.resolver.resolve_all(target_lock)
            composition = compose_resources(resolved)
            _ = composition.layers
            original_mode = stat.S_IMODE(lock_path.stat().st_mode)
        except (
            ResourceResolutionError,
            ResourceCompositionError,
            OSError,
            ValueError,
        ) as exc:
            raise ResourceUpdateError(
                f"Historical resource lock failed validation: {exc}"
            ) from exc

        summary = ({
            "resource_id": "*",
            "change_type": "rollback",
            "current_version": None,
            "target_version": None,
            "source": "history",
            "reason": f"Rollback of history entry {history_id}.",
        },)

        try:
            rollback_entry = history.prepare_transition(
                current_bytes,
                target_bytes,
                operation="rollback",
                summary=summary,
                parent_history_id=history_id,
            )
        except (ResourceLockHistoryError, OSError, ValueError) as exc:
            raise ResourceUpdateError(
                f"Could not prepare rollback history: {exc}"
            ) from exc

        temp_path = None

        try:
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{lock_path.name}.",
                suffix=".tmp",
                dir=lock_path.parent,
            )
            temp_path = Path(temp_name)

            with os.fdopen(fd, "wb") as temp_file:
                temp_file.write(target_bytes)
                temp_file.flush()
                os.fsync(temp_file.fileno())

            os.chmod(temp_path, original_mode)

            # Recheck immediately before replacement.
            if self._fingerprint(lock_path.read_bytes()) != entry.after_sha256:
                raise ResourceUpdateError(
                    "The active resource lock changed during rollback; "
                    f"it was not replaced. Prepared history ID: "
                    f"{rollback_entry.history_id}"
                )

            os.replace(temp_path, lock_path)
            temp_path = None

        except ResourceUpdateError:
            raise
        except OSError as exc:
            raise ResourceUpdateError(
                "Could not atomically restore historical resource lock. "
                f"Prepared history ID: {rollback_entry.history_id}. "
                f"Error: {exc}"
            ) from exc
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        try:
            history.mark_committed(rollback_entry.history_id)
        except (ResourceLockHistoryError, OSError, ValueError) as exc:
            raise ResourceUpdateError(
                "The historical lock was restored, but its rollback "
                "history entry could not be marked committed. "
                f"History ID: {rollback_entry.history_id}. Error: {exc}"
            ) from exc

        return rollback_entry.history_id

    def _activate_plan_locked(
        self,
        lock_path: str | Path,
        plan: ResourceUpdatePlan,
    ) -> str:
        """Perform the validated resource lock activation."""
        if not isinstance(plan, ResourceUpdatePlan):
            raise ResourceUpdateError("Invalid resource update plan.")

        if not plan.valid or plan.validation_errors:
            raise ResourceUpdateError(
                "Cannot activate an invalid update plan: "
                + "; ".join(plan.validation_errors)
            )

        lock_path = Path(lock_path)

        try:
            current_bytes = lock_path.read_bytes()
        except OSError as exc:
            raise ResourceUpdateError(
                f"Cannot read resource lock '{lock_path}': {exc}"
            ) from exc

        if self._fingerprint(current_bytes) != plan.original_lock_sha256:
            raise ResourceUpdateError(
                "Resource lock changed after the update preview; "
                "generate a new preview."
            )

        proposed_lock = plan.proposed_lock

        try:
            resolved = self.resolver.resolve_all(proposed_lock)
            composition = compose_resources(resolved)
            _ = composition.layers
        except (
            ResourceResolutionError,
            ResourceCompositionError,
            ValueError,
        ) as exc:
            raise ResourceUpdateError(
                f"Update plan failed activation validation: {exc}"
            ) from exc

        try:
            serialized = yaml.safe_dump(
                proposed_lock,
                sort_keys=False,
                allow_unicode=True,
            ).encode("utf-8")
            original_mode = stat.S_IMODE(lock_path.stat().st_mode)
        except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
            raise ResourceUpdateError(
                f"Cannot prepare updated resource lock: {exc}"
            ) from exc

        summary = tuple(
            {
                "resource_id": change.resource_id,
                "change_type": change.change_type,
                "current_version": change.current_version,
                "target_version": change.target_version,
                "source": change.source,
                "reason": change.reason,
            }
            for change in plan.changes
        )

        history = ResourceLockHistory(self._history_root(lock_path))

        try:
            # Link this activation to the latest committed transition only
            # when that transition's resulting snapshot is exactly the
            # currently active lock. If the lock was edited outside the
            # lifecycle manager, do not invent a provenance relationship.
            committed_entries = tuple(
                item for item in history.list_entries()
                if item.status == "committed"
            )
            parent_history_id = None
            if committed_entries:
                latest_committed = committed_entries[-1]
                if latest_committed.after_sha256 == plan.original_lock_sha256:
                    parent_history_id = latest_committed.history_id

            entry = history.prepare_transition(
                current_bytes,
                serialized,
                operation="activate",
                summary=summary,
                parent_history_id=parent_history_id,
            )
        except (ResourceLockHistoryError, OSError, ValueError) as exc:
            raise ResourceUpdateError(
                f"Could not prepare resource lock history: {exc}"
            ) from exc

        temp_path = None

        try:
            fd, temp_name = tempfile.mkstemp(
                prefix=f".{lock_path.name}.",
                suffix=".tmp",
                dir=lock_path.parent,
            )
            temp_path = Path(temp_name)

            with os.fdopen(fd, "wb") as temp_file:
                temp_file.write(serialized)
                temp_file.flush()
                os.fsync(temp_file.fileno())

            os.chmod(temp_path, original_mode)

            if self._fingerprint(lock_path.read_bytes()) != (
                plan.original_lock_sha256
            ):
                raise ResourceUpdateError(
                    "Resource lock changed during activation; "
                    f"the original lock was not replaced. "
                    f"Prepared history ID: {entry.history_id}"
                )

            os.replace(temp_path, lock_path)
            temp_path = None

        except ResourceUpdateError:
            raise
        except OSError as exc:
            raise ResourceUpdateError(
                "Could not atomically activate resource update. "
                f"Prepared history ID: {entry.history_id}. Error: {exc}"
            ) from exc
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

        try:
            history.mark_committed(entry.history_id)
        except (ResourceLockHistoryError, OSError, ValueError) as exc:
            raise ResourceUpdateError(
                "The resource lock was activated, but its history entry "
                f"could not be marked committed. History ID: "
                f"{entry.history_id}. Error: {exc}"
            ) from exc

        return entry.history_id
