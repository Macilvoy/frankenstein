import hashlib
from pathlib import Path

import pytest

from core.context.engine import ContextAssemblyError, ContextEngine
from core.context.models import ContextRequest
from core.orchestrator.models import TaskResourceReference
from core.resources.task_store import TaskResourceStore


def pinned_reference(content):
    return TaskResourceReference(
        id="task-guide",
        type="instruction",
        version="1.0.0",
        checksum=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )


def test_context_engine_adds_exact_pinned_task_resource(tmp_path):
    store = TaskResourceStore(tmp_path / "task-resources")
    reference = pinned_reference("Follow the task-specific guide.")
    store.install("task-123", reference, "Follow the task-specific guide.")
    engine = ContextEngine(task_resource_store=store)

    result = engine.build(
        ContextRequest(
            task_id="task-123",
            task_description="Complete the task.",
            task_resources=(reference,),
        )
    )

    item = next(item for item in result.items if item.provenance.source_name == "task")
    assert item.content == "Follow the task-specific guide."
    assert item.provenance.resource_id == "task-guide"
    assert Path(item.provenance.package_path).parts[-2:] == ("task-guide", "1.0.0")
    engine.close()


def test_context_engine_fails_closed_when_task_store_is_not_configured():
    engine = ContextEngine()
    reference = pinned_reference("Pinned content.")

    with pytest.raises(ContextAssemblyError, match="no trusted task resource store"):
        engine.build(
            ContextRequest(
                task_id="task-123",
                task_description="Complete the task.",
                task_resources=(reference,),
            )
        )
    engine.close()


def test_context_engine_fails_closed_when_pinned_package_is_missing(tmp_path):
    engine = ContextEngine(
        task_resource_store=TaskResourceStore(tmp_path / "task-resources")
    )
    reference = pinned_reference("Pinned content.")

    with pytest.raises(ContextAssemblyError, match="Cannot resolve pinned task resource"):
        engine.build(
            ContextRequest(
                task_id="task-123",
                task_description="Complete the task.",
                task_resources=(reference,),
            )
        )
    engine.close()


def test_context_engine_rejects_task_resource_when_resource_context_excluded(tmp_path):
    from core.context.models import SourceRestrictions

    store = TaskResourceStore(tmp_path / "task-resources")
    reference = pinned_reference("Pinned content.")
    store.install("task-123", reference, "Pinned content.")
    engine = ContextEngine(task_resource_store=store)

    with pytest.raises(ContextAssemblyError, match="resource context is excluded"):
        engine.build(
            ContextRequest(
                task_id="task-123",
                task_description="Complete the task.",
                task_resources=(reference,),
                source_restrictions=SourceRestrictions(
                    excluded_sources=frozenset({"resource"})
                ),
            )
        )
    engine.close()


def test_context_request_preserves_durable_task_resource_pins():
    from core.orchestrator.models import TaskRequest

    reference = pinned_reference("Pinned content.")
    task_request = TaskRequest(
        request="Complete the task.",
        project_id="project-1",
        checkout_id="checkout-1",
        acceptance_criteria=("Verify the result.",),
        task_resources=(reference,),
    )

    request = ContextRequest.from_task_request("task-123", task_request)

    assert request.task_id == "task-123"
    assert request.task_description == "Complete the task."
    assert request.project_id == "project-1"
    assert request.checkout_location_id == "checkout-1"
    assert request.acceptance_criteria == ("Verify the result.",)
    assert request.task_resources == (reference,)


def test_task_resource_pin_takes_precedence_over_project_resource(tmp_path):
    from types import SimpleNamespace

    content = "Task-scoped instructions."
    reference = pinned_reference(content)
    engine = ContextEngine(
        task_resource_store=TaskResourceStore(tmp_path / "task-resources")
    )
    request = ContextRequest(
        task_id="task-123",
        task_description="Complete the task.",
        task_resources=(reference,),
    )
    project_resource = SimpleNamespace(
        manifest={
            "id": reference.id,
            "name": "Project guide",
            "metadata": {},
        },
        content="Lower-precedence project instructions.",
        package_path=tmp_path / "project" / reference.id / reference.version,
        content_path=None,
        source="project",
    )
    runtime = SimpleNamespace(
        config=SimpleNamespace(manifest={}),
        location_snapshot=None,
        id="project-1",
        resources=SimpleNamespace(resources=(project_resource,)),
    )
    items = []

    engine._add_project_context(items, request, runtime)

    assert items == []
    engine.close()
