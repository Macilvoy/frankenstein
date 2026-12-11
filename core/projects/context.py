from __future__ import annotations

from dataclasses import dataclass

from core.resources.resolver import ResolvedResource, ResolvedResourceSet


@dataclass(frozen=True)
class ProjectContext:
    """Immutable organization of a project's resolved resources."""

    mandatory: tuple[ResolvedResource, ...]
    project: tuple[ResolvedResource, ...]
    global_: tuple[ResolvedResource, ...]
    builtin: tuple[ResolvedResource, ...]
    overrides: tuple[ResolvedResource, ...]

    @classmethod
    def from_resources(cls, resource_set: ResolvedResourceSet) -> ProjectContext:
        resources = resource_set.resources

        return cls(
            mandatory=tuple(
                resource
                for resource in resources
                if resource.manifest.get("metadata", {}).get("mandatory") is True
            ),
            project=tuple(
                resource for resource in resources if resource.source == "project"
            ),
            global_=tuple(
                resource for resource in resources if resource.source == "global"
            ),
            builtin=tuple(
                resource for resource in resources if resource.source == "builtin"
            ),
            overrides=tuple(
                resource
                for resource in resources
                if resource.source == "project" and resource.override_of is not None
            ),
        )
