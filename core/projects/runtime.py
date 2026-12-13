from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from core.projects.context import ProjectContext
from core.projects.loader import ProjectConfig, load_project
from core.projects.location_models import ProjectLocationSnapshot
from core.projects.location_registry import ProjectLocationRegistry
from core.resources import ResourceResolver, ResolvedResourceSet, ResourceSelection


@dataclass(frozen=True)
class ProjectRuntime:
    config: ProjectConfig
    resources: ResolvedResourceSet
    location_snapshot: ProjectLocationSnapshot | None = None

    @property
    def id(self) -> str:
        return self.config.id

    @property
    def selection(self) -> ResourceSelection:
        """Provide read-only inspection of the resolved project resources."""
        return ResourceSelection(self.resources)

    @property
    def context(self) -> ProjectContext:
        """Provide resources organized by source and mandatory status."""
        return ProjectContext.from_resources(self.resources)


def load_project_runtime(
    project_dir: str | Path,
    *,
    builtin_root: str | Path,
    global_root: str | Path,
) -> ProjectRuntime:
    """Load project configuration and resolve its locked resources."""
    directory = Path(project_dir).resolve()
    config = load_project(directory)

    resolver = ResourceResolver(
        builtin_root=builtin_root,
        global_root=global_root,
        project_root=directory / ".frankenstein" / "resources",
    )

    resources = resolver.resolve_all(config.resource_lock)

    return ProjectRuntime(
        config=config,
        resources=resources,
    )


def load_registered_project_runtime(
    project_id: str,
    *,
    builtin_root: str | Path,
    global_root: str | Path,
    location_registry: ProjectLocationRegistry | None = None,
    location_id: UUID | None = None,
) -> ProjectRuntime:
    """Load a registered project from a verified, pinned checkout."""
    registry = location_registry or ProjectLocationRegistry()

    snapshot = registry.get_snapshot(project_id, location_id)

    # Verify the checkout before loading any project configuration or resources.
    registry.verify_location(project_id, snapshot.location_id)

    runtime = load_project_runtime(
        snapshot.canonical_path,
        builtin_root=builtin_root,
        global_root=global_root,
    )

    if runtime.id != project_id:
        raise RuntimeError(
            f"Loaded project ID '{runtime.id}' does not match "
            f"registered project ID '{project_id}'."
        )

    return replace(runtime, location_snapshot=snapshot)
