import hashlib

import pytest

from core.orchestrator.models import TaskRequest, TaskResourceReference
from core.orchestrator.service import OrchestrationService, OrchestrationServiceError
from core.resources.task_store import TaskResourceStore


class RecordingTaskRepository:
    def __init__(self, *, fail_create=False):
        self.tasks = []
        self.fail_create = fail_create

    def create_task(self, task):
        if self.fail_create:
            raise RuntimeError("database unavailable")
        self.tasks.append(task)
        return task


def pin(resource_id, content, version="1.0.0"):
    return TaskResourceReference(
        id=resource_id,
        type="instruction",
        version=version,
        checksum=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )


def test_create_task_with_resources_installs_before_persisting(tmp_path):
    content = "Use the approved workflow."
    reference = pin("workflow.instructions", content)
    repository = RecordingTaskRepository()
    store = TaskResourceStore(tmp_path / "task-store")
    service = OrchestrationService(
        task_repository=repository,
        task_resource_store=store,
    )

    task = service.create_task_with_resources(
        TaskRequest("Build the feature", task_resources=(reference,)),
        resources={reference.id: content},
    )

    assert repository.tasks == [task]
    assert store.resolve(task.id, reference).content == content


def test_create_task_with_resources_rejects_missing_or_extra_content_before_install(
    tmp_path,
):
    content = "Use the approved workflow."
    reference = pin("workflow.instructions", content)
    repository = RecordingTaskRepository()
    store = TaskResourceStore(tmp_path / "task-store")
    service = OrchestrationService(
        task_repository=repository,
        task_resource_store=store,
    )
    request = TaskRequest("Build the feature", task_resources=(reference,))

    with pytest.raises(OrchestrationServiceError, match="does not match"):
        service.create_task_with_resources(request, resources={})
    with pytest.raises(OrchestrationServiceError, match="does not match"):
        service.create_task_with_resources(
            request,
            resources={reference.id: content, "unexpected": "extra"},
        )

    assert repository.tasks == []
    assert store.scan_inventory(()) == ((), ())


def test_create_task_with_resources_leaves_identifiable_orphan_on_persistence_failure(
    tmp_path,
):
    content = "Use the approved workflow."
    reference = pin("workflow.instructions", content)
    repository = RecordingTaskRepository(fail_create=True)
    store = TaskResourceStore(tmp_path / "task-store")
    service = OrchestrationService(
        task_repository=repository,
        task_resource_store=store,
    )

    with pytest.raises(OrchestrationServiceError, match="Task persistence failed"):
        service.create_task_with_resources(
            TaskRequest("Build the feature", task_resources=(reference,)),
            resources={reference.id: content},
        )

    orphaned, problems = store.scan_inventory(())
    assert len(orphaned) == 1
    assert orphaned[0].resource_id == reference.id
    assert problems == ()
    assert repository.tasks == []


def test_create_task_with_resources_reports_partial_installation_failure(
    tmp_path, monkeypatch
):
    first_content = "First resource."
    second_content = "Second resource."
    first = pin("first.instructions", first_content)
    second = pin("second.instructions", second_content)
    repository = RecordingTaskRepository()
    store = TaskResourceStore(tmp_path / "task-store")
    original_install = store.install
    calls = 0

    def fail_second_install(task_id, reference, content):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated second package failure")
        return original_install(task_id, reference, content)

    monkeypatch.setattr(store, "install", fail_second_install)
    service = OrchestrationService(
        task_repository=repository,
        task_resource_store=store,
    )

    with pytest.raises(OrchestrationServiceError, match="Task resource installation failed"):
        service.create_task_with_resources(
            TaskRequest("Build the feature", task_resources=(first, second)),
            resources={
                first.id: first_content,
                second.id: second_content,
            },
        )

    orphaned, problems = store.scan_inventory(())
    assert len(orphaned) == 1
    assert orphaned[0].resource_id == first.id
    assert problems == ()
    assert repository.tasks == []


def test_create_task_with_resources_requires_configured_store():
    repository = RecordingTaskRepository()
    service = OrchestrationService(task_repository=repository)
    content = "Use the approved workflow."
    reference = pin("workflow.instructions", content)

    with pytest.raises(OrchestrationServiceError, match="not configured"):
        service.create_task_with_resources(
            TaskRequest("Build the feature", task_resources=(reference,)),
            resources={reference.id: content},
        )
