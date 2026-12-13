from __future__ import annotations

from dataclasses import dataclass

from core.resources.resolver import ResolvedResource, ResolvedResourceSet


class ResourceCompositionError(ValueError):
    """Raised when explicitly declared resource composition is invalid."""


@dataclass(frozen=True)
class ComposedResource:
    """A resource and its explicitly declared, ordered extensions."""

    resource: ResolvedResource
    extensions: tuple[ComposedResource, ...] = ()

    @property
    def id(self) -> str:
        return self.resource.manifest["id"]

    @property
    def strategy(self) -> str | None:
        declaration = self.resource.manifest.get("extends")
        return declaration.get("strategy") if declaration else None

    @property
    def order(self) -> int | None:
        declaration = self.resource.manifest.get("extends")
        return declaration.get("order") if declaration else None

    @property
    def layers(self) -> tuple[ResolvedResource, ...]:
        """Return this resource and descendants in deterministic tree order."""
        result = [self.resource]
        for extension in self.extensions:
            result.extend(extension.layers)
        return tuple(result)


@dataclass(frozen=True)
class ResourceComposition:
    """Explicit composition roots derived from a resolved resource set."""

    roots: tuple[ComposedResource, ...]

    @property
    def layers(self) -> tuple[ResolvedResource, ...]:
        """Return all composed resources in root and extension order."""
        result: list[ResolvedResource] = []
        for root in self.roots:
            result.extend(root.layers)
        return tuple(result)


def compose_resources(
    resource_set: ResolvedResourceSet,
) -> ResourceComposition:
    """Build an immutable composition tree without merging or modifying content.

    Resources without an ``extends`` declaration become composition roots.
    Extensions are attached to their declared base and sorted by ``order``.
    """
    by_id: dict[str, ResolvedResource] = {}

    for resource in resource_set.resources:
        resource_id = resource.manifest["id"]
        if resource_id in by_id:
            raise ResourceCompositionError(
                f"Duplicate resource ID '{resource_id}' in resolved resource set."
            )
        by_id[resource_id] = resource

    children: dict[str, list[ResolvedResource]] = {}
    extension_ids: set[str] = set()
    sibling_orders: dict[str, set[int]] = {}

    for resource in resource_set.resources:
        declaration = resource.manifest.get("extends")
        if declaration is None:
            continue

        resource_id = resource.manifest["id"]
        base_id = declaration.get("id")
        strategy = declaration.get("strategy")
        order = declaration.get("order")

        if strategy not in {"layer", "append"}:
            raise ResourceCompositionError(
                f"Resource '{resource_id}' declares unsupported "
                f"composition strategy '{strategy}'."
            )

        if base_id not in by_id:
            raise ResourceCompositionError(
                f"Resource '{resource_id}' extends missing resource '{base_id}'."
            )

        base = by_id[base_id]
        resource_type = resource.manifest.get("type")
        base_type = base.manifest.get("type")

        if resource_type != base_type:
            raise ResourceCompositionError(
                f"Resource '{resource_id}' and base '{base_id}' "
                "must have the same resource type."
            )

        if declaration.get("type") != base_type:
            raise ResourceCompositionError(
                f"Resource '{resource_id}' declares an incorrect base type "
                f"for '{base_id}'."
            )

        if declaration.get("version") != base.manifest.get("version"):
            raise ResourceCompositionError(
                f"Resource '{resource_id}' declares an incorrect base version "
                f"for '{base_id}'."
            )

        if strategy == "append" and resource_type != "workflow":
            raise ResourceCompositionError(
                f"Resource '{resource_id}' uses 'append', which is only "
                "supported for workflow resources."
            )

        if not isinstance(order, int) or isinstance(order, bool) or order < 0:
            raise ResourceCompositionError(
                f"Resource '{resource_id}' has an invalid extension order."
            )

        orders = sibling_orders.setdefault(base_id, set())
        if order in orders:
            raise ResourceCompositionError(
                f"Duplicate extension order {order} for base '{base_id}'."
            )
        orders.add(order)

        children.setdefault(base_id, []).append(resource)
        extension_ids.add(resource_id)

    for extensions in children.values():
        extensions.sort(key=lambda item: item.manifest["extends"]["order"])

    visiting: set[str] = set()
    built: dict[str, ComposedResource] = {}

    def build(resource_id: str) -> ComposedResource:
        if resource_id in visiting:
            raise ResourceCompositionError(
                f"Resource extension cycle detected at '{resource_id}'."
            )

        if resource_id in built:
            return built[resource_id]

        visiting.add(resource_id)
        resource = by_id[resource_id]
        composed_extensions = tuple(
            build(extension.manifest["id"])
            for extension in children.get(resource_id, ())
        )
        visiting.remove(resource_id)

        result = ComposedResource(
            resource=resource,
            extensions=composed_extensions,
        )
        built[resource_id] = result
        return result

    roots = tuple(
        build(resource.manifest["id"])
        for resource in resource_set.resources
        if resource.manifest["id"] not in extension_ids
    )

    # Validate disconnected components too. A cycle has no root, so it
    # would otherwise escape traversal and be reported as merely unresolved.
    for resource_id in by_id:
        if resource_id not in built:
            build(resource_id)

    if len(built) != len(by_id):
        unresolved = sorted(set(by_id) - set(built))
        raise ResourceCompositionError(
            f"Could not construct composition for resources: {unresolved}."
        )

    return ResourceComposition(roots=roots)
