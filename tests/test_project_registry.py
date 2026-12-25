import json
import shutil
from pathlib import Path

import pytest
import yaml

from core.projects.registry import ProjectRegistry, ProjectRegistryError


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples" / "project-configs"


def make_project(root: Path, directory: str, project_id: str):
    target = root / directory / ".frankenstein"
    target.mkdir(parents=True)
    source = EXAMPLES / "sample-project" / ".frankenstein" / "project.yaml"
    manifest = yaml.safe_load(source.read_text(encoding="utf-8"))
    manifest["id"] = project_id
    (target / "project.yaml").write_text(
        yaml.safe_dump(manifest, sort_keys=False),
        encoding="utf-8",
    )


def test_discover_example_projects():
    registry = ProjectRegistry(EXAMPLES)
    projects = registry.discover()

    assert {project["id"] for project in projects} == {
        "sample-project",
        "secondary-project",
    }


def test_get_project_by_id():
    registry = ProjectRegistry(EXAMPLES)
    project = registry.get("sample-project")
    assert project["id"] == "sample-project"


def test_missing_projects_directory_is_rejected(tmp_path):
    registry = ProjectRegistry(tmp_path / "missing")
    with pytest.raises(ProjectRegistryError, match="does not exist"):
        registry.discover()


def test_missing_project_is_rejected(tmp_path):
    registry = ProjectRegistry(tmp_path)
    with pytest.raises(ProjectRegistryError, match="Project not found"):
        registry.get("missing")


def test_project_id_is_independent_of_directory_name(tmp_path):
    make_project(tmp_path, "some-folder", "stable-project")
    registry = ProjectRegistry(tmp_path)

    assert registry.get("stable-project")["id"] == "stable-project"


def test_duplicate_project_ids_are_rejected(tmp_path):
    make_project(tmp_path, "project-a", "same-project")
    make_project(tmp_path, "project-b", "same-project")
    registry = ProjectRegistry(tmp_path)

    with pytest.raises(ProjectRegistryError, match="Duplicate project ID"):
        registry.discover()


def test_malformed_manifest_is_rejected(tmp_path):
    config_dir = tmp_path / "broken" / ".frankenstein"
    config_dir.mkdir(parents=True)
    (config_dir / "project.yaml").write_text(
        "schema_version: [broken",
        encoding="utf-8",
    )
    registry = ProjectRegistry(tmp_path)

    with pytest.raises(ProjectRegistryError, match="Invalid YAML"):
        registry.discover()


def test_invalid_project_id_is_rejected(tmp_path):
    registry = ProjectRegistry(tmp_path)

    with pytest.raises(ProjectRegistryError, match="Invalid project ID"):
        registry.get("../outside")
