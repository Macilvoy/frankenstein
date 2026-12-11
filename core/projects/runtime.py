from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from core.projects.context import ProjectContext
from core.projects.loader import ProjectConfig, load_project
from core.resources import ResourceResolver, ResolvedResourceSet, ResourceSelection


@dataclass(frozen=True)
class ProjectRuntime:
    config: ProjectConfig
    resources: ResolvedResourceSet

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
