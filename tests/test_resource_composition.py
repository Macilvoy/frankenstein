from pathlib import Path

import pytest

from core.resources.composition import (
    ResourceCompositionError,
    compose_resources,
)
from core.resources.resolver import ResolvedResource, ResolvedResourceSet


def make_resource(resource_id, *, extends=None, resource_type="workflow",
                  version="1.0.0", source="project", content=None):
    manifest = {
        "id": resource_id,
        "type": resource_type,
        "version": version,
    }
    if extends is not None:
        manifest["extends"] = extends

    return ResolvedResource(
        manifest=manifest,
        content=content if content is not None else f"content:{resource_id}",
        package_path=Path("/resources") / resource_id / version,
        content_path=Path("/resources") / resource_id / version / "content.md",
        source=source,
        override_of=None,
    )


def extension(base_id, *, base_type="workflow", base_version="1.0.0",
              strategy="layer", order=0):
    return {
        "id": base_id,
        "type": base_type,
        "version": base_version,
        "strategy": strategy,
        "order": order,
    }


def resolve(*resources):
    return ResolvedResourceSet(resources=tuple(resources))


def test_composition_without_extensions_preserves_roots_and_content():
    base = make_resource("workflow.base", content="original")
    other = make_resource("workflow.other")

    result = compose_resources(resolve(base, other))

    assert [root.id for root in result.roots] == [
        "workflow.base",
        "workflow.other",
    ]
    assert result.layers == (base, other)
    assert base.content == "original"


def test_composition_orders_sibling_extensions_by_declared_order():
    base = make_resource("workflow.base")
    second = make_resource(
        "workflow.second",
        extends=extension("workflow.base", order=20),
    )
    first = make_resource(
        "workflow.first",
        extends=extension("workflow.base", order=10),
    )

    result = compose_resources(resolve(base, second, first))

    assert len(result.roots) == 1
    assert [item.manifest["id"] for item in result.layers] == [
        "workflow.base",
        "workflow.first",
        "workflow.second",
    ]


def test_composition_preserves_extension_chains():
    base = make_resource("workflow.base")
    middle = make_resource(
        "workflow.middle",
        extends=extension("workflow.base", order=10),
    )
    leaf = make_resource(
        "workflow.leaf",
        extends=extension("workflow.middle", order=5),
    )

    result = compose_resources(resolve(base, middle, leaf))

    assert [item.manifest["id"] for item in result.layers] == [
        "workflow.base",
        "workflow.middle",
        "workflow.leaf",
    ]
    assert result.roots[0].extensions[0].extensions[0].id == "workflow.leaf"


def test_layer_strategy_preserves_independent_content():
    base = make_resource("instruction.base", resource_type="instruction")
    extension_resource = make_resource(
        "instruction.extra",
        resource_type="instruction",
        extends=extension(
            "instruction.base",
            base_type="instruction",
            strategy="layer",
        ),
        content="separate instruction",
    )

    result = compose_resources(resolve(base, extension_resource))

    assert [item.content for item in result.layers] == [
        base.content,
        "separate instruction",
    ]


def test_append_strategy_is_rejected_for_non_workflow_resources():
    base = make_resource("instruction.base", resource_type="instruction")
    extension_resource = make_resource(
        "instruction.extra",
        resource_type="instruction",
        extends=extension(
            "instruction.base",
            base_type="instruction",
            strategy="append",
        ),
    )

    with pytest.raises(ResourceCompositionError, match="only supported"):
        compose_resources(resolve(base, extension_resource))


def test_append_strategy_is_accepted_for_workflows():
    base = make_resource("workflow.base")
    extension_resource = make_resource(
        "workflow.extra",
        extends=extension("workflow.base", strategy="append"),
    )

    result = compose_resources(resolve(base, extension_resource))

    assert result.roots[0].extensions[0].strategy == "append"


def test_composition_rejects_missing_base():
    extension_resource = make_resource(
        "workflow.extra",
        extends=extension("workflow.missing"),
    )

    with pytest.raises(ResourceCompositionError, match="missing resource"):
        compose_resources(resolve(extension_resource))


def test_composition_rejects_duplicate_sibling_order():
    base = make_resource("workflow.base")
    first = make_resource(
        "workflow.first",
        extends=extension("workflow.base", order=10),
    )
    second = make_resource(
        "workflow.second",
        extends=extension("workflow.base", order=10),
    )

    with pytest.raises(ResourceCompositionError, match="Duplicate extension order"):
        compose_resources(resolve(base, first, second))


def test_composition_rejects_extension_cycles():
    first = make_resource(
        "workflow.first",
        extends=extension("workflow.second"),
    )
    second = make_resource(
        "workflow.second",
        extends=extension("workflow.first"),
    )

    with pytest.raises(ResourceCompositionError, match="cycle"):
        compose_resources(resolve(first, second))


def test_composition_preserves_resource_provenance():
    base = make_resource("workflow.base", source="global")
    extension_resource = make_resource(
        "workflow.extra",
        extends=extension("workflow.base"),
        source="project",
    )

    result = compose_resources(resolve(base, extension_resource))

    assert result.layers[0].source == "global"
    assert result.layers[1].source == "project"
    assert result.layers[0].package_path == base.package_path
    assert result.layers[1].package_path == extension_resource.package_path
