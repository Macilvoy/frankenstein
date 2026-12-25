import shutil
from pathlib import Path

import pytest
import yaml

from core.projects.location_registry import (
    ProjectLocationNotFoundError,
    ProjectLocationRegistry,
)
from core.projects.runtime import load_registered_project_runtime


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples" / "project-configs"


def prepare_project(tmp_path):
    project_dir = tmp_path / "sample-project"
    shutil.copytree(EXAMPLES / "sample-project", project_dir)

    lock = {
        "schema_version": 1,
        "lock_version": 1,
        "generated_by": "registered-runtime-test",
        "resources": [
            {
                "id": "core.safety-baseline",
                "type": "instruction",
                "version": "1.0.0",
                "source": "builtin",
            },
            {
                "id": "workflow.python-development",
                "type": "workflow",
                "version": "1.0.0",
                "source": "builtin",
            },
        ],
    }

    lock_path = project_dir / ".frankenstein" / "resource-lock.yaml"
    lock_path.write_text(
        yaml.safe_dump(lock, sort_keys=False),
        encoding="utf-8",
    )

    return project_dir


def test_registered_runtime_loads_verified_active_checkout(tmp_path):
    project_dir = prepare_project(tmp_path)
    global_root = tmp_path / "global"
    global_root.mkdir()

    registry = ProjectLocationRegistry(
        registry_dir=tmp_path / "registry"
    )
    location = registry.register(project_dir)

    runtime = load_registered_project_runtime(
        "sample-project",
        builtin_root=ROOT / "resources",
        global_root=global_root,
        location_registry=registry,
    )

    assert runtime.id == "sample-project"
    assert runtime.location_snapshot is not None
    assert runtime.location_snapshot.project_id == "sample-project"
    assert runtime.location_snapshot.location_id == location.location_id
    assert runtime.location_snapshot.canonical_path == project_dir.resolve()
    assert runtime.selection.by_id("core.safety-baseline") is not None


def test_registered_runtime_rejects_project_without_active_checkout(tmp_path):
    project_dir = prepare_project(tmp_path)
    global_root = tmp_path / "global"
    global_root.mkdir()

    registry = ProjectLocationRegistry(
        registry_dir=tmp_path / "registry"
    )
    location = registry.register(project_dir)
    registry.unregister("sample-project", location.location_id)

    with pytest.raises(ProjectLocationNotFoundError):
        load_registered_project_runtime(
            "sample-project",
            builtin_root=ROOT / "resources",
            global_root=global_root,
            location_registry=registry,
        )


def test_registered_runtime_rejects_changed_manifest(tmp_path):
    project_dir = prepare_project(tmp_path)
    global_root = tmp_path / "global"
    global_root.mkdir()

    registry = ProjectLocationRegistry(
        registry_dir=tmp_path / "registry"
    )
    registry.register(project_dir)

    manifest = project_dir / ".frankenstein" / "project.yaml"
    manifest.write_text(
        manifest.read_text(encoding="utf-8") + "\n# modified\n",
        encoding="utf-8",
    )

    from core.projects.location_registry import (
        ProjectLocationVerificationError,
    )

    with pytest.raises(ProjectLocationVerificationError):
        load_registered_project_runtime(
            "sample-project",
            builtin_root=ROOT / "resources",
            global_root=global_root,
            location_registry=registry,
        )
