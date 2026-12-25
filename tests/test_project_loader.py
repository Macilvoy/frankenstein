import json
import shutil
from pathlib import Path

import pytest
import yaml

from core.projects.loader import load_project
from core.projects.registry import ProjectRegistryError


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples" / "project-configs"


def copy_project(tmp_path: Path, project_id: str = "sample-project") -> Path:
    source = EXAMPLES / project_id
    target = tmp_path / project_id
    shutil.copytree(source, target)
    return target


def config_dir(project_dir: Path) -> Path:
    return project_dir / ".frankenstein"


def test_load_complete_project():
    project = load_project(EXAMPLES / "sample-project")
    assert project.id == "sample-project"
    assert "roles" in project.roles
    assert isinstance(project.resource_lock, dict)


def test_load_secondary_project():
    project = load_project(EXAMPLES / "secondary-project")
    assert project.id == "secondary-project"
    assert project.manifest["id"] == "secondary-project"


def test_missing_project_directory_is_rejected(tmp_path):
    with pytest.raises(ProjectRegistryError, match="does not exist"):
        load_project(tmp_path / "missing")


@pytest.mark.parametrize(
    "filename",
    ["project.yaml", "roles.yaml", "resource-lock.yaml"],
)
def test_missing_required_config_is_rejected(tmp_path, filename):
    project_dir = copy_project(tmp_path)
    target = config_dir(project_dir) / filename
    target.unlink()

    with pytest.raises(ProjectRegistryError, match="is missing"):
        load_project(project_dir)


def test_invalid_roles_config_is_rejected(tmp_path):
    project_dir = copy_project(tmp_path)
    (config_dir(project_dir) / "roles.yaml").write_text(
        "invalid: true",
        encoding="utf-8",
    )

    with pytest.raises(ProjectRegistryError, match="Invalid roles configuration"):
        load_project(project_dir)


def test_project_id_is_independent_of_directory_name(tmp_path):
    project_dir = copy_project(tmp_path)
    renamed = tmp_path / "different-name"
    project_dir.rename(renamed)

    assert load_project(renamed).id == "sample-project"


def test_config_path_cannot_escape_project_config_directory(tmp_path):
    project_dir = copy_project(tmp_path)
    manifest_path = config_dir(project_dir) / "project.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["roles_file"] = "../outside.yaml"
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False),
        encoding="utf-8",
    )

    with pytest.raises(ProjectRegistryError, match="escapes .frankenstein"):
        load_project(project_dir)


def make_runtime_resource(root, resource_id, content):
    package = root / "workflows" / resource_id / "1.0.0"
    package.mkdir(parents=True)

    (package / "resource.json").write_text(
        json.dumps({
            "schema_version": 1,
            "id": resource_id,
            "type": "workflow",
            "version": "1.0.0",
            "description": "Runtime test workflow",
            "content_path": "workflow.md",
        }),
        encoding="utf-8",
    )
    (package / "workflow.md").write_text(content, encoding="utf-8")


def test_load_project_runtime_resolves_locked_resources(tmp_path):
    from core.projects.runtime import load_project_runtime

    project_dir = copy_project(tmp_path)
    builtin = tmp_path / "builtin"
    global_root = tmp_path / "global"
    project_resources = config_dir(project_dir) / "resources"

    for root in (builtin, global_root, project_resources):
        root.mkdir(parents=True)

    entries = [
        ("workflow.builtin", "builtin", builtin, "builtin content"),
        ("workflow.global", "global", global_root, "global content"),
        ("workflow.project", "project", project_resources, "project content"),
    ]

    for resource_id, source, root, content in entries:
        make_runtime_resource(root, resource_id, content)

    lock = {
        "schema_version": 1,
        "resources": [
            {
                "id": resource_id,
                "type": "workflow",
                "version": "1.0.0",
                "source": source,
            }
            for resource_id, source, _, _ in entries
        ],
    }

    (config_dir(project_dir) / "resource-lock.yaml").write_text(
        yaml.safe_dump(lock, sort_keys=False),
        encoding="utf-8",
    )

    runtime = load_project_runtime(
        project_dir,
        builtin_root=builtin,
        global_root=global_root,
    )

    assert runtime.id == "sample-project"
    assert runtime.config.id == "sample-project"
    assert [
        resource.manifest["id"] for resource in runtime.resources.resources
    ] == [entry[0] for entry in entries]
    assert [
        resource.content for resource in runtime.resources.resources
    ] == [entry[3] for entry in entries]


def test_load_project_runtime_rejects_unresolvable_lock_entry(tmp_path):
    from core.projects.runtime import load_project_runtime
    from core.resources.resolver import ResourceResolutionError

    project_dir = copy_project(tmp_path)
    builtin = tmp_path / "builtin"
    global_root = tmp_path / "global"
    builtin.mkdir()
    global_root.mkdir()

    with pytest.raises(ResourceResolutionError, match="manifest not found"):
        load_project_runtime(
            project_dir,
            builtin_root=builtin,
            global_root=global_root,
        )


def test_source_root_defaults_to_checkout_root(tmp_path):
    project_dir = copy_project(tmp_path)
    manifest_path = project_dir / ".frankenstein" / "project.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest.pop("source_root", None)
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    project = load_project(project_dir)

    assert project.checkout_root == project_dir.resolve()
    assert project.source_root == project_dir.resolve()
    assert "source_root" not in project.manifest


def test_source_root_resolves_relative_to_manifest_directory(tmp_path):
    project_dir = copy_project(tmp_path)
    backend = project_dir / "backend"
    backend.mkdir()

    manifest_path = project_dir / ".frankenstein" / "project.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["source_root"] = "../backend"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    project = load_project(project_dir)

    assert project.source_root == backend.resolve()
    assert project.checkout_root == project_dir.resolve()


def test_explicit_dot_source_root_preserves_its_meaning(tmp_path):
    project_dir = copy_project(tmp_path)
    manifest_path = project_dir / ".frankenstein" / "project.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["source_root"] = "."
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    project = load_project(project_dir)

    assert project.source_root == (project_dir / ".frankenstein").resolve()
    assert project.manifest["source_root"] == "."


@pytest.mark.parametrize("value", ["../../outside", "../.."])
def test_source_root_cannot_escape_checkout(tmp_path, value):
    project_dir = copy_project(tmp_path)
    manifest_path = project_dir / ".frankenstein" / "project.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["source_root"] = value
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    with pytest.raises(ProjectRegistryError, match="source_root"):
        load_project(project_dir)


def test_source_root_must_exist_as_directory(tmp_path):
    project_dir = copy_project(tmp_path)
    manifest_path = project_dir / ".frankenstein" / "project.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["source_root"] = "../missing-source"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    with pytest.raises(ProjectRegistryError, match="does not exist"):
        load_project(project_dir)

