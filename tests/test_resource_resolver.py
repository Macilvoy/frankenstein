import hashlib
import json
from pathlib import Path

import pytest

from core.resources.resolver import (
    ResourceResolutionError,
    ResourceResolver,
)


def make_resource(
    root,
    *,
    content="hello",
    content_path="workflow.md",
    resource_id="workflow.example",
    create_content=True,
    **manifest_overrides,
):
    package = root / "workflows" / resource_id / "1.0.0"
    package.mkdir(parents=True)

    manifest = {
        "schema_version": 1,
        "id": resource_id,
        "type": "workflow",
        "version": "1.0.0",
        "description": "Test workflow",
        "content_path": content_path,
    }
    manifest.update(manifest_overrides)

    if "content" in manifest:
        manifest.pop("content_path", None)
    elif create_content:
        target = package / manifest["content_path"]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    (package / "resource.json").write_text(
        json.dumps(manifest),
        encoding="utf-8",
    )
    return package


def make_resolver(tmp_path):
    builtin = tmp_path / "builtin"
    global_root = tmp_path / "global"
    project = tmp_path / "project" / ".frankenstein" / "resources"

    for root in (builtin, global_root, project):
        root.mkdir(parents=True)

    return ResourceResolver(
        builtin_root=builtin,
        global_root=global_root,
        project_root=project,
    ), builtin, global_root, project


def make_entry(**overrides):
    entry = {
        "id": "workflow.example",
        "type": "workflow",
        "version": "1.0.0",
        "source": "builtin",
    }
    entry.update(overrides)
    return entry


def test_resolve_builtin_resource(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin)

    result = resolver.resolve(make_entry())

    assert result.manifest["id"] == "workflow.example"
    assert result.content == "hello"
    assert result.content_path.is_file()


def test_resolve_project_resource_from_project_root(tmp_path):
    resolver, _, _, project = make_resolver(tmp_path)
    make_resource(project)

    result = resolver.resolve(make_entry(source="project"))

    assert result.content == "hello"
    assert result.package_path.is_relative_to(project)


def test_resolve_inline_content(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    package = builtin / "workflows" / "workflow.example" / "1.0.0"
    package.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "id": "workflow.example",
        "type": "workflow",
        "version": "1.0.0",
        "description": "Inline workflow",
        "content": "inline content",
    }
    (package / "resource.json").write_text(json.dumps(manifest), encoding="utf-8")

    result = resolver.resolve(make_entry())

    assert result.content == "inline content"
    assert result.content_path is None


def test_disabled_resource_is_skipped(tmp_path):
    resolver, _, _, _ = make_resolver(tmp_path)

    assert resolver.resolve(make_entry(enabled=False)) is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "workflow.other"),
        ("type", "skill"),
        ("version", "2.0.0"),
    ],
)
def test_lock_manifest_mismatch_is_rejected(tmp_path, field, value):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, **{field: value})

    with pytest.raises(ResourceResolutionError, match=f"{field} mismatch"):
        resolver.resolve(make_entry())


def test_missing_manifest_is_rejected(tmp_path):
    resolver, _, _, _ = make_resolver(tmp_path)

    with pytest.raises(ResourceResolutionError, match="manifest not found"):
        resolver.resolve(make_entry())


def test_missing_content_file_is_rejected(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, content_path="missing.md", create_content=False)

    with pytest.raises(ResourceResolutionError, match="content file not found"):
        resolver.resolve(make_entry())


def test_content_path_traversal_is_rejected(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, content_path="../../outside.md")

    with pytest.raises(ResourceResolutionError, match="escapes its package"):
        resolver.resolve(make_entry())


def test_unsupported_external_source_is_rejected(tmp_path):
    resolver, _, _, _ = make_resolver(tmp_path)

    with pytest.raises(ResourceResolutionError, match="Unsupported resource source"):
        resolver.resolve(make_entry(source="external"))


def test_lock_checksum_is_verified(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin)
    wrong_checksum = hashlib.sha256(b"not the resource").hexdigest()

    with pytest.raises(ResourceResolutionError, match="lock checksum mismatch"):
        resolver.resolve(make_entry(checksum=wrong_checksum))


def test_manifest_checksum_is_verified(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(
        builtin,
        checksum=hashlib.sha256(b"wrong content").hexdigest(),
    )

    with pytest.raises(ResourceResolutionError, match="manifest checksum mismatch"):
        resolver.resolve(make_entry())


def test_absolute_content_path_is_rejected(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, content_path=str(tmp_path / "outside.md"))

    with pytest.raises(ResourceResolutionError, match="must be relative"):
        resolver.resolve(make_entry())



@pytest.mark.parametrize(
    "entry",
    [
        None,
        [],
        {},
        {"id": "workflow.example", "type": "workflow", "version": "1.0.0"},
        {
            "id": "workflow.example",
            "type": "workflow",
            "version": "1.0.0",
            "source": "builtin",
            "enabled": "false",
        },
    ],
)
def test_invalid_lock_entries_are_rejected(tmp_path, entry):
    resolver, _, _, _ = make_resolver(tmp_path)

    with pytest.raises(ResourceResolutionError):
        resolver.resolve(entry)


@pytest.mark.parametrize("field,value", [
    ("id", "../outside"),
    ("id", "folder/workflow"),
    ("id", ".."),
    ("version", "../outside"),
    ("version", "folder/1.0.0"),
])
def test_unsafe_path_segments_are_rejected(tmp_path, field, value):
    resolver, _, _, _ = make_resolver(tmp_path)

    with pytest.raises(ResourceResolutionError, match="safe path segment"):
        resolver.resolve(make_entry(**{field: value}))


@pytest.mark.parametrize("checksum", [
    "not-a-checksum",
    "abc",
    123,
])
def test_invalid_lock_checksum_is_rejected(tmp_path, checksum):
    resolver, _, _, _ = make_resolver(tmp_path)

    with pytest.raises(ResourceResolutionError, match="SHA-256"):
        resolver.resolve(make_entry(checksum=checksum))


def test_manifest_symlink_escape_is_rejected(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    package = make_resource(builtin)
    outside = tmp_path / "outside-resource.json"
    outside.write_text(
        json.dumps({
            "schema_version": 1,
            "id": "workflow.example",
            "type": "workflow",
            "version": "1.0.0",
            "description": "Outside manifest",
            "content": "outside",
        }),
        encoding="utf-8",
    )

    manifest = package / "resource.json"
    manifest.unlink()

    try:
        manifest.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this system.")

    with pytest.raises(ResourceResolutionError, match="manifest path escapes"):
        resolver.resolve(make_entry())



def test_resolve_all_preserves_lock_order(tmp_path):
    from core.resources.resolver import ResolvedResourceSet

    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, resource_id="workflow.first", content="first")
    make_resource(builtin, resource_id="workflow.second", content="second")

    lock = {
        "schema_version": 1,
        "resources": [
            make_entry(id="workflow.second"),
            make_entry(id="workflow.first"),
        ],
    }

    result = resolver.resolve_all(lock)

    assert isinstance(result, ResolvedResourceSet)
    assert [item.manifest["id"] for item in result.resources] == [
        "workflow.second",
        "workflow.first",
    ]
    assert [item.content for item in result.resources] == ["second", "first"]


def test_resolve_all_skips_disabled_resources(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin)

    lock = {
        "schema_version": 1,
        "resources": [
            make_entry(id="workflow.disabled", enabled=False),
            make_entry(),
        ],
    }

    result = resolver.resolve_all(lock)

    assert len(result.resources) == 1
    assert result.resources[0].manifest["id"] == "workflow.example"
    assert result.resources[0].source == "builtin"
    assert result.resources[0].override_of is None


def test_resolve_all_returns_empty_collection_when_all_disabled(tmp_path):
    resolver, _, _, _ = make_resolver(tmp_path)

    lock = {
        "schema_version": 1,
        "resources": [make_entry(enabled=False)],
    }

    result = resolver.resolve_all(lock)

    assert result.resources == ()


def test_resolve_all_reports_resource_and_lock_index_on_failure(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, resource_id="workflow.first")

    lock = {
        "schema_version": 1,
        "resources": [
            make_entry(id="workflow.first"),
            make_entry(id="workflow.missing"),
        ],
    }

    with pytest.raises(
        ResourceResolutionError,
        match=r"lock index 1 \(workflow.missing\)",
    ):
        resolver.resolve_all(lock)


@pytest.mark.parametrize("lock", [
    None,
    [],
    {},
    {"schema_version": 1, "resources": "not-a-list"},
    {"schema_version": 99, "resources": []},
])
def test_resolve_all_rejects_invalid_lock_documents(tmp_path, lock):
    resolver, _, _, _ = make_resolver(tmp_path)

    with pytest.raises(ResourceResolutionError, match="Invalid resource lock"):
        resolver.resolve_all(lock)

def test_resolve_all_supports_mixed_resource_sources(tmp_path):
    resolver, builtin, global_root, project = make_resolver(tmp_path)

    make_resource(
        builtin,
        resource_id="workflow.builtin",
        content="builtin content",
    )
    make_resource(
        global_root,
        resource_id="workflow.global",
        content="global content",
    )
    make_resource(
        project,
        resource_id="workflow.project",
        content="project content",
    )

    lock = {
        "schema_version": 1,
        "resources": [
            make_entry(
                id="workflow.builtin",
                source="builtin",
            ),
            make_entry(
                id="workflow.global",
                source="global",
            ),
            make_entry(
                id="workflow.project",
                source="project",
            ),
        ],
    }

    result = resolver.resolve_all(lock)

    assert [item.manifest["id"] for item in result.resources] == [
        "workflow.builtin",
        "workflow.global",
        "workflow.project",
    ]
    assert [item.content for item in result.resources] == [
        "builtin content",
        "global content",
        "project content",
    ]
    assert result.resources[0].package_path.is_relative_to(builtin)
    assert result.resources[1].package_path.is_relative_to(global_root)
    assert result.resources[2].package_path.is_relative_to(project)

def test_resolve_all_accepts_locked_dependency(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, resource_id="workflow.dependency")
    make_resource(
        builtin,
        resource_id="workflow.parent",
        dependencies=[
            {"id": "workflow.dependency", "version": "1.0.0"}
        ],
    )

    result = resolver.resolve_all({
        "schema_version": 1,
        "resources": [
            make_entry(id="workflow.parent"),
            make_entry(id="workflow.dependency"),
        ],
    })

    assert [item.manifest["id"] for item in result.resources] == [
        "workflow.parent",
        "workflow.dependency",
    ]


def test_resolve_all_rejects_missing_required_dependency(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(
        builtin,
        dependencies=[
            {"id": "workflow.missing", "version": "1.0.0"}
        ],
    )

    with pytest.raises(ResourceResolutionError, match="missing from the resource lock"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [make_entry()],
        })


def test_resolve_all_allows_missing_optional_dependency(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(
        builtin,
        dependencies=[
            {
                "id": "workflow.optional",
                "version": "1.0.0",
                "optional": True,
            }
        ],
    )

    result = resolver.resolve_all({
        "schema_version": 1,
        "resources": [make_entry()],
    })

    assert len(result.resources) == 1


def test_resolve_all_rejects_disabled_required_dependency(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(
        builtin,
        dependencies=[
            {"id": "workflow.dependency", "version": "1.0.0"}
        ],
    )

    with pytest.raises(ResourceResolutionError, match="disabled"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [
                make_entry(),
                make_entry(id="workflow.dependency", enabled=False),
            ],
        })


def test_resolve_all_allows_disabled_optional_dependency(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(
        builtin,
        dependencies=[
            {
                "id": "workflow.dependency",
                "version": "1.0.0",
                "optional": True,
            }
        ],
    )

    result = resolver.resolve_all({
        "schema_version": 1,
        "resources": [
            make_entry(),
            make_entry(id="workflow.dependency", enabled=False),
        ],
    })

    assert len(result.resources) == 1


def test_resolve_all_rejects_dependency_version_mismatch(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, resource_id="workflow.dependency")
    make_resource(
        builtin,
        resource_id="workflow.parent",
        dependencies=[
            {"id": "workflow.dependency", "version": "2.0.0"}
        ],
    )

    with pytest.raises(ResourceResolutionError, match="requires.*2.0.0"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [
                make_entry(id="workflow.parent"),
                make_entry(id="workflow.dependency"),
            ],
        })


def test_resolve_all_rejects_duplicate_lock_ids(tmp_path):
    resolver, _, _, _ = make_resolver(tmp_path)

    with pytest.raises(ResourceResolutionError, match="Duplicate resource ID"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [make_entry(), make_entry()],
        })


def test_resolve_all_rejects_duplicate_manifest_dependencies(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, resource_id="workflow.dependency")
    make_resource(
        builtin,
        resource_id="workflow.parent",
        dependencies=[
            {"id": "workflow.dependency", "version": "1.0.0"},
            {"id": "workflow.dependency", "version": "1.0.0"},
        ],
    )

    with pytest.raises(ResourceResolutionError, match="duplicate dependency"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [
                make_entry(id="workflow.parent"),
                make_entry(id="workflow.dependency"),
            ],
        })


def test_resolve_all_rejects_dependency_cycle(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(
        builtin,
        resource_id="workflow.first",
        dependencies=[
            {"id": "workflow.second", "version": "1.0.0"}
        ],
    )
    make_resource(
        builtin,
        resource_id="workflow.second",
        dependencies=[
            {"id": "workflow.first", "version": "1.0.0"}
        ],
    )

    with pytest.raises(ResourceResolutionError, match="cycle detected"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [
                make_entry(id="workflow.first"),
                make_entry(id="workflow.second"),
            ],
        })


def test_resolve_all_validates_transitive_dependencies(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, resource_id="workflow.third")
    make_resource(
        builtin,
        resource_id="workflow.second",
        dependencies=[
            {"id": "workflow.third", "version": "1.0.0"}
        ],
    )
    make_resource(
        builtin,
        resource_id="workflow.first",
        dependencies=[
            {"id": "workflow.second", "version": "1.0.0"}
        ],
    )

    result = resolver.resolve_all({
        "schema_version": 1,
        "resources": [
            make_entry(id="workflow.first"),
            make_entry(id="workflow.second"),
            make_entry(id="workflow.third"),
        ],
    })

    assert len(result.resources) == 3


def test_resolve_all_rejects_non_object_lock_entry(tmp_path):
    resolver, _, _, _ = make_resolver(tmp_path)

    lock = {
        "schema_version": 1,
        "resources": [None],
    }

    with pytest.raises(
        ResourceResolutionError,
        match="Invalid resource lock",
    ):
        resolver.resolve_all(lock)


def test_resolve_all_rejects_missing_resource_id(tmp_path):
    resolver, _, _, _ = make_resolver(tmp_path)

    entry = make_entry(enabled=False)
    del entry["id"]

    lock = {
        "schema_version": 1,
        "resources": [entry],
    }

    with pytest.raises(
        ResourceResolutionError,
        match="Invalid resource lock",
    ):
        resolver.resolve_all(lock)


def test_resolve_all_rejects_non_boolean_enabled_flag(tmp_path):
    resolver, _, _, _ = make_resolver(tmp_path)

    lock = {
        "schema_version": 1,
        "resources": [make_entry(enabled="false")],
    }

    with pytest.raises(
        ResourceResolutionError,
        match="Invalid resource lock",
    ):
        resolver.resolve_all(lock)


def test_content_symlink_escape_is_rejected(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    package = make_resource(builtin)

    outside = tmp_path / "outside-content.md"
    outside.write_text("outside content", encoding="utf-8")

    content = package / "workflow.md"
    content.unlink()

    try:
        content.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this system.")

    with pytest.raises(
        ResourceResolutionError,
        match="content path escapes its package",
    ):
        resolver.resolve(make_entry())


def test_content_symlink_loop_is_rejected(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    package = make_resource(builtin)

    content = package / "workflow.md"
    content.unlink()

    try:
        content.symlink_to(content)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable on this system.")

    with pytest.raises(
        ResourceResolutionError,
        match="Cannot resolve resource content path|Resource content file not found",
    ):
        resolver.resolve(make_entry())

def make_instruction_resource(root, *, version="1.0.0", mandatory=True):
    package = root / "instructions" / "instruction.example" / version
    package.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "id": "instruction.example",
        "type": "instruction",
        "version": version,
        "description": "Test instruction",
        "content_path": "instruction.md",
        "metadata": {"mandatory": mandatory},
    }
    (package / "instruction.md").write_text("instruction content", encoding="utf-8")
    (package / "resource.json").write_text(json.dumps(manifest), encoding="utf-8")
    return package


def make_project_workflow(project, *, version="2.0.0"):
    package = project / "workflows" / "workflow.example" / version
    package.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "id": "workflow.example",
        "type": "workflow",
        "version": version,
        "description": "Project replacement workflow",
        "content_path": "workflow.md",
    }
    (package / "workflow.md").write_text("project workflow", encoding="utf-8")
    (package / "resource.json").write_text(json.dumps(manifest), encoding="utf-8")
    return package


def test_resolve_all_accepts_valid_project_override(tmp_path):
    resolver, _, global_root, project = make_resolver(tmp_path)
    make_resource(global_root, content="global workflow")
    make_project_workflow(project)

    result = resolver.resolve_all({
        "schema_version": 1,
        "resources": [
            make_entry(
                version="2.0.0",
                source="project",
                override_of={"source": "global", "version": "1.0.0"},
            )
        ],
    })

    assert len(result.resources) == 1
    assert result.resources[0].content == "project workflow"
    assert result.resources[0].package_path.is_relative_to(project)
    assert result.resources[0].source == "project"
    assert result.resources[0].override_of == {
        "source": "global",
        "version": "1.0.0",
    }
    assert result.resources[0].source == "project"
    assert result.resources[0].override_of == {
        "source": "global",
        "version": "1.0.0",
    }


def test_resolve_all_rejects_override_with_missing_global_baseline(tmp_path):
    resolver, _, _, project = make_resolver(tmp_path)
    make_project_workflow(project)

    with pytest.raises(ResourceResolutionError, match="global override baseline"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [
                make_entry(
                    version="2.0.0",
                    source="project",
                    override_of={"source": "global", "version": "1.0.0"},
                )
            ],
        })


def test_resolve_all_rejects_override_with_wrong_global_checksum(tmp_path):
    resolver, _, global_root, project = make_resolver(tmp_path)
    make_resource(global_root)
    make_project_workflow(project)

    with pytest.raises(ResourceResolutionError, match="checksum mismatch"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [
                make_entry(
                    version="2.0.0",
                    source="project",
                    override_of={
                        "source": "global",
                        "version": "1.0.0",
                        "checksum": "0" * 64,
                    },
                )
            ],
        })


def test_resolve_all_rejects_missing_mandatory_resource(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_instruction_resource(builtin)

    with pytest.raises(ResourceResolutionError, match="(?i)mandatory resource.*missing"):
        resolver.resolve_all({"schema_version": 1, "resources": []})


def test_resolve_all_rejects_disabled_mandatory_resource(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_instruction_resource(builtin)

    with pytest.raises(ResourceResolutionError, match="Mandatory resource"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [{
                "id": "instruction.example",
                "type": "instruction",
                "version": "1.0.0",
                "source": "builtin",
                "enabled": False,
            }],
        })


def test_resolve_all_rejects_mandatory_resource_override(tmp_path):
    resolver, builtin, _, project = make_resolver(tmp_path)
    make_instruction_resource(builtin)
    project_package = project / "instructions" / "instruction.example" / "2.0.0"
    project_package.mkdir(parents=True)
    manifest = {
        "schema_version": 1,
        "id": "instruction.example",
        "type": "instruction",
        "version": "2.0.0",
        "description": "Attempted safety replacement",
        "content": "weakened instructions",
    }
    (project_package / "resource.json").write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(ResourceResolutionError, match="Mandatory resource"):
        resolver.resolve_all({
            "schema_version": 1,
            "resources": [{
                "id": "instruction.example",
                "type": "instruction",
                "version": "2.0.0",
                "source": "project",
                "override_of": {"source": "global", "version": "1.0.0"},
            }],
        })




def test_resource_selection_inspects_and_filters_resolved_resources(tmp_path):
    from core.resources import ResourceSelection

    resolver, builtin, global_root, project = make_resolver(tmp_path)
    make_resource(builtin, resource_id="workflow.builtin")
    make_resource(global_root, resource_id="workflow.global")
    make_resource(global_root, resource_id="workflow.example", content="global baseline")
    make_project_workflow(project)

    result = resolver.resolve_all({
        "schema_version": 1,
        "resources": [
            make_entry(id="workflow.builtin"),
            make_entry(id="workflow.global", source="global"),
            make_entry(
                id="workflow.example",
                version="2.0.0",
                source="project",
                override_of={"source": "global", "version": "1.0.0"},
            ),
        ],
    })

    selection = ResourceSelection(result)

    assert [item.manifest["id"] for item in selection.all()] == [
        "workflow.builtin",
        "workflow.global",
        "workflow.example",
    ]
    assert selection.by_id("workflow.global").source == "global"
    assert selection.by_id("missing") is None
    assert [item.source for item in selection.by_type("workflow")] == [
        "builtin",
        "global",
        "project",
    ]
    assert [item.manifest["id"] for item in selection.by_source("project")] == [
        "workflow.example",
    ]
    assert len(selection.overrides()) == 1
    assert selection.overrides()[0].override_of == {
        "source": "global",
        "version": "1.0.0",
    }


@pytest.mark.parametrize(
    ("constraint", "installed", "compatible"),
    [
        (">=0.1,<0.2", "0.1.0", True),
        (">=0.2", "0.1.0", False),
        ("==0.1.*", "0.1.4", True),
        ("<1.0", "1.0.0", False),
    ],
)
def test_resource_frankenstein_compatibility_constraint(
    tmp_path, constraint, installed, compatible,
):
    builtin = tmp_path / "builtin"
    global_root = tmp_path / "global"
    project = tmp_path / "project"
    for root in (builtin, global_root, project):
        root.mkdir()
    make_resource(
        builtin,
        compatibility={"frankenstein": constraint},
    )
    resolver = ResourceResolver(
        builtin_root=builtin,
        global_root=global_root,
        project_root=project,
        frankenstein_version=installed,
    )

    if compatible:
        assert resolver.resolve(make_entry()) is not None
    else:
        with pytest.raises(ResourceResolutionError, match="requires Frankenstein"):
            resolver.resolve(make_entry())


def test_resource_rejects_invalid_frankenstein_compatibility_constraint(tmp_path):
    resolver, builtin, _, _ = make_resolver(tmp_path)
    make_resource(builtin, compatibility={"frankenstein": "not-a-version-range"})

    with pytest.raises(ResourceResolutionError, match="invalid Frankenstein version constraint"):
        resolver.resolve(make_entry())
