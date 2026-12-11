from __future__ import annotations

from dataclasses import dataclass

from .resolver import ResolvedResource, ResolvedResourceSet


@dataclass(frozen=True)
class ResourceSelection:
    """Read-only inspection and filtering of resolved resources."""

    resource_set: ResolvedResourceSet

    def all(self) -> tuple[ResolvedResource, ...]:
        return self.resource_set.resources

    def by_id(self, resource_id: str) -> ResolvedResource | None:
        return next(
            (
                resource
                for resource in self.resource_set.resources
                if resource.manifest["id"] == resource_id
            ),
            None,
        )

    def by_type(self, resource_type: str) -> tuple[ResolvedResource, ...]:
        return tuple(
            resource
            for resource in self.resource_set.resources
            if resource.manifest["type"] == resource_type
        )

    def by_source(self, source: str) -> tuple[ResolvedResource, ...]:
        return tuple(
            resource
            for resource in self.resource_set.resources
            if resource.source == source
        )

    def overrides(self) -> tuple[ResolvedResource, ...]:
        return tuple(
            resource
            for resource in self.resource_set.resources
            if resource.override_of is not None
        )
