import shutil
from pathlib import Path

import yaml

from core.projects.runtime import load_project_runtime


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples" / "project-configs"


def write_test_lock(project_dir):
    lock = {
        "schema_version": 1,
        "lock_version": 1,
        "generated_by": "runtime-test",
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


def test_project_runtime_resolves_real_builtin_resources(tmp_path):
    project_dir = tmp_path / "sample-project"
    shutil.copytree(EXAMPLES / "sample-project", project_dir)

    global_root = tmp_path / "global"
    global_root.mkdir()
    write_test_lock(project_dir)

    runtime = load_project_runtime(
        project_dir,
        builtin_root=ROOT / "resources",
        global_root=global_root,
    )

    assert runtime.id == "sample-project"
    assert [
        resource.manifest["id"]
        for resource in runtime.resources.resources
    ] == [
        "core.safety-baseline",
        "workflow.python-development",
    ]

    assert all(resource.content.strip() for resource in runtime.resources.resources)


def test_project_runtime_exposes_resource_selection(tmp_path):
    project_dir = tmp_path / "sample-project"
    shutil.copytree(EXAMPLES / "sample-project", project_dir)

    global_root = tmp_path / "global"
    global_root.mkdir()
    write_test_lock(project_dir)

    runtime = load_project_runtime(
        project_dir,
        builtin_root=ROOT / "resources",
        global_root=global_root,
    )

    assert runtime.selection.all() == runtime.resources.resources
    assert runtime.selection.by_id("core.safety-baseline").source == "builtin"
    assert len(runtime.selection.by_type("instruction")) == 1
    assert runtime.selection.overrides() == ()
