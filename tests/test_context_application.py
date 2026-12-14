import shutil
from pathlib import Path

import pytest
import yaml

from core.application import ApplicationRuntime
from core.context import ContextEngine, ContextRequest
from core.projects.location_registry import ProjectLocationRegistry


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples" / "project-configs"


class StubEnvironment:
    def close(self):
        pass


def prepare_project(tmp_path, name="project-one"):
    project_dir = tmp_path / name
    shutil.copytree(EXAMPLES / "trendscope", project_dir)

    lock = {
        "schema_version": 1,
        "lock_version": 1,
        "generated_by": "context-application-test",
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


def make_application(tmp_path, registry):
    global_root = tmp_path / "global"
    global_root.mkdir()

    return ApplicationRuntime(
        environment=StubEnvironment(),
        context=ContextEngine(),
        location_registry=registry,
        builtin_resource_root=ROOT / "resources",
        global_resource_root=global_root,
    )


def test_application_builds_context_for_verified_checkout_with_metrics(tmp_path):
    project_dir = prepare_project(tmp_path)
    registry = ProjectLocationRegistry(
        registry_dir=tmp_path / "registry"
    )
    location = registry.register(project_dir)
    application = make_application(tmp_path, registry)

    try:
        outcome = application.build_context_with_metrics(
            ContextRequest(
                task_id="context-app-001",
                task_description="Update the project",
                project_id="trendscope",
                checkout_location_id=str(location.location_id),
            )
        )

        assert outcome.result.task_id == "context-app-001"
        assert outcome.result.project_id == "trendscope"
        assert outcome.result.checkout_location_id == str(location.location_id)
        assert outcome.metrics.task_id == "context-app-001"
        assert outcome.metrics.project_id == "trendscope"
        assert outcome.metrics.checkout_location_id == str(location.location_id)
        assert outcome.metrics.preparation_ms >= 0
    finally:
        application.close()


def test_application_rejects_conflicting_checkout_selection(tmp_path):
    first = prepare_project(tmp_path, "checkout-one")
    second = prepare_project(tmp_path, "checkout-two")

    registry = ProjectLocationRegistry(
        registry_dir=tmp_path / "registry"
    )
    first_location = registry.register(first)
    second_location = registry.register(second, make_active=False)
    application = make_application(tmp_path, registry)

    try:
        request = ContextRequest(
            task_id="context-app-002",
            task_description="Update the project",
            project_id="trendscope",
            checkout_location_id=str(first_location.location_id),
        )

        with pytest.raises(ValueError, match="conflicts"):
            application.build_context_with_metrics(
                request,
                location_id=second_location.location_id,
            )
    finally:
        application.close()
