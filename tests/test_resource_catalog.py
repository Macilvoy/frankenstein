import hashlib
import json
from pathlib import Path

import pytest

from core.resources.catalog import ResourceCatalog
from core.resources.resolver import ResourceResolutionError


TYPE_DIRECTORIES = {
    "instruction": "instructions",
    "workflow": "workflows",
}


def make_package(root, resource_id, version, *, resource_type="workflow",
                 content="resource content", checksum=None):
    package = (
        root
        / TYPE_DIRECTORIES[resource_type]
        / resource_id
        / version
    )
    package.mkdir(parents=True)

    manifest = {
        "schema_version": 1,
        "id": resource_id,
        "type": resource_type,
        "version": version,
        "description": "Test resource package",
        "content": content,
    }
    if checksum is not None:
        manifest["checksum"] = checksum

    (package / "resource.json").write_text(
        json.dumps(manifest),
        encoding="utf-8",
    )
    return package


def make_catalog(tmp_path):
    roots = {
        name: tmp_path / name
        for name in ("builtin", "global", "project")
    }
    for root in roots.values():
        root.mkdir()

    catalog = ResourceCatalog(
        builtin_root=roots["builtin"],
        global_root=roots["global"],
        project_root=roots["project"],
    )
    return catalog, roots


def test_list_versions_returns_validated_packages_in_deterministic_order(tmp_path):
    catalog, roots = make_catalog(tmp_path)
    make_package(roots["global"], "workflow.example", "2.0.0")
    make_package(roots["global"], "workflow.example", "1.0.0")

    versions = catalog.list_versions(
        "workflow.example", "workflow", "global"
    )

    assert [item.version for item in versions] == ["1.0.0", "2.0.0"]
    assert all(item.id == "workflow.example" for item in versions)
    assert all(item.source == "global" for item in versions)


def test_inspect_returns_content_sha256_and_package_path(tmp_path):
    catalog, roots = make_catalog(tmp_path)
    package = make_package(
        roots["project"],
        "workflow.example",
        "1.0.0",
        content="known content",
    )

    result = catalog.inspect(
        "workflow.example", "workflow", "1.0.0", "project"
    )

    assert result.checksum == hashlib.sha256(
        b"known content"
    ).hexdigest()
    assert result.package_path == package.resolve()


def test_list_versions_returns_empty_tuple_for_unknown_resource(tmp_path):
    catalog, _ = make_catalog(tmp_path)

    assert catalog.list_versions(
        "workflow.missing", "workflow", "global"
    ) == ()


def test_inspect_rejects_missing_version(tmp_path):
    catalog, _ = make_catalog(tmp_path)

    with pytest.raises(ResourceResolutionError, match="manifest not found"):
        catalog.inspect(
            "workflow.missing", "workflow", "1.0.0", "global"
        )


def test_inspect_rejects_invalid_manifest(tmp_path):
    catalog, roots = make_catalog(tmp_path)
    package = (
        roots["global"]
        / "workflows"
        / "workflow.example"
        / "1.0.0"
    )
    package.mkdir(parents=True)
    (package / "resource.json").write_text("{", encoding="utf-8")

    with pytest.raises(ResourceResolutionError):
        catalog.inspect(
            "workflow.example", "workflow", "1.0.0", "global"
        )


def test_inspect_rejects_manifest_checksum_mismatch(tmp_path):
    catalog, roots = make_catalog(tmp_path)
    make_package(
        roots["global"],
        "workflow.example",
        "1.0.0",
        content="actual content",
        checksum="0" * 64,
    )

    with pytest.raises(ResourceResolutionError, match="checksum mismatch"):
        catalog.inspect(
            "workflow.example", "workflow", "1.0.0", "global"
        )


def test_inspect_rejects_unsafe_identity_and_source(tmp_path):
    catalog, _ = make_catalog(tmp_path)

    with pytest.raises(ResourceResolutionError, match="Invalid resource ID"):
        catalog.inspect("../escape", "workflow", "1.0.0", "global")

    with pytest.raises(ResourceResolutionError, match="Unsupported resource source"):
        catalog.inspect(
            "workflow.example", "workflow", "1.0.0", "external"
        )


def test_catalog_does_not_modify_installed_package(tmp_path):
    catalog, roots = make_catalog(tmp_path)
    package = make_package(
        roots["global"], "workflow.example", "1.0.0"
    )
    before = {
        path.relative_to(package): path.read_bytes()
        for path in package.rglob("*")
        if path.is_file()
    }

    catalog.list_versions(
        "workflow.example", "workflow", "global"
    )

    after = {
        path.relative_to(package): path.read_bytes()
        for path in package.rglob("*")
        if path.is_file()
    }
    assert after == before


def test_catalog_rejects_symlinked_resource_directory_outside_store(tmp_path):
    catalog, roots = make_catalog(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()

    link = roots["global"] / "workflows" / "workflow.escape"
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks are unavailable in this environment.")

    with pytest.raises(ResourceResolutionError, match="escapes"):
        catalog.list_versions(
            "workflow.escape", "workflow", "global"
        )


@pytest.mark.parametrize(
    ("resource_id", "resource_type", "content_filename"),
    [
        (
            "core.safety-baseline",
            "instruction",
            "SAFETY.md",
        ),
        (
            "workflow.python-development",
            "workflow",
            "workflow.md",
        ),
    ],
)
def test_catalog_discovers_real_builtin_resources(
    resource_id,
    resource_type,
    content_filename,
):
    from pathlib import Path

    repository_root = Path(__file__).resolve().parents[1]
    resources_root = repository_root / "resources"

    catalog = ResourceCatalog(
        builtin_root=resources_root,
        global_root=repository_root / "nonexistent-global-resources",
        project_root=repository_root / "nonexistent-project-resources",
    )

    versions = catalog.list_versions(
        resource_id,
        resource_type,
        "builtin",
    )

    assert len(versions) == 1

    resource = versions[0]
    assert resource.id == resource_id
    assert resource.type == resource_type
    assert resource.version == "1.0.0"
    assert resource.source == "builtin"

    content_path = resource.package_path / content_filename
    assert content_path.is_file()

    expected_checksum = hashlib.sha256(
        content_path.read_bytes()
    ).hexdigest()

    assert resource.checksum == expected_checksum

