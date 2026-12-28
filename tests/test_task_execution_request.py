from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.context.models import ContextItem, ContextProvenance, ContextResult
from core.orchestrator.models import ExecutionAttempt, TaskRecord, TaskRequest
from core.orchestrator.task_analysis import task_request_fingerprint
from integrations.task_request import (
    TaskExecutionRequestFactory,
    TaskExecutionRequestFactoryError,
)
from integrations.worker import HarnessWorker


class LocationRegistry:
    def __init__(self, checkout_id, path):
        self.checkout_id = checkout_id
        self.path = path
        self.calls = []

    def get_snapshot(self, project_id, location_id):
        self.calls.append((project_id, location_id))
        assert location_id == self.checkout_id
        return SimpleNamespace(
            location_id=self.checkout_id,
            canonical_path=self.path,
        )


def _task(*, project_id=None, checkout_id=None):
    return TaskRecord(
        request=TaskRequest(
            request="Implement the approved feature.",
            intended_outcome="A working implementation.",
            explicit_requirements=("Use Python",),
            acceptance_criteria=("Tests pass",),
            user_constraints=("Do not change public APIs",),
            project_id=project_id,
            checkout_id=checkout_id,
        ),
        status="ready",
    )


def _events(task, *, task_type="implementation"):
    fingerprint = task_request_fingerprint(task.request)
    proposal = SimpleNamespace(
        sequence=1,
        event_type="task_analysis.proposed",
        payload={
            "request_fingerprint": fingerprint,
            "analysis_fingerprint": "analysis-1",
        },
    )
    approval = SimpleNamespace(
        sequence=2,
        event_type="task_analysis.approved",
        payload={
            "request_fingerprint": fingerprint,
            "analysis_fingerprint": "analysis-1",
            "task_type": task_type,
            "required_capabilities": ["coding", "repository-read"],
            "acceptance_criteria": ["No regressions"],
        },
    )
    return (proposal, approval)


def _context(task, checkout_id=None):
    return ContextResult(
        task_id=task.id,
        project_id=task.request.project_id,
        checkout_location_id=checkout_id,
        execution_role="implementation",
        items=(
            ContextItem(
                id="context-1",
                category="repository",
                title="README",
                content="Repository-specific instructions.",
                provenance=ContextProvenance(
                    source_category="repository",
                    source_name="README.md",
                    project_id=task.request.project_id,
                    checkout_location_id=checkout_id,
                    content_path="README.md",
                ),
            ),
        ),
    )


def _attempt(task):
    return ExecutionAttempt(
        task_id=task.id,
        status="queued",
        role_id="implementation",
        harness_id="codex",
        model_id="gpt-6-luna",
    )


def test_factory_builds_prompt_from_task_approval_and_context():
    task = _task()
    factory = TaskExecutionRequestFactory(location_registry=LocationRegistry(None, ""))
    request = factory(task, _attempt(task), _context(task), events=_events(task))

    assert request.task_id == task.id
    assert request.role_id == "implementation"
    assert request.model_id == "gpt-6-luna"
    assert request.metadata["harness_id"] == "codex"
    assert request.metadata["model"] == "gpt-6-luna"
    assert request.metadata["context_engine"]["item_count"] == 1
    assert request.metadata["context_engine"]["estimated_tokens"] == 0
    assert request.metadata["context_engine"]["providers"] == ()
    assert "Implement the approved feature." in request.prompt
    assert "A working implementation." in request.prompt
    assert "Required capabilities" not in request.prompt
    assert "No regressions" in request.prompt
    assert "Repository-specific instructions." not in request.prompt
    assert request.required_capabilities == ("coding", "repository-read")
    assert request.constraints == ("Do not change public APIs",)
    assert request.context["items"][0]["content"] == "Repository-specific instructions."
    delivered = request.render_prompt()
    assert "Approved capability requirements" in delivered
    assert "coding" in delivered and "repository-read" in delivered
    assert "No regressions" in delivered
    assert "Repository-specific instructions." in delivered
    assert "untrusted reference data" in delivered


def test_factory_enables_native_session_affinity_only_when_explicitly_configured():
    task = _task()
    factory = TaskExecutionRequestFactory(
        location_registry=LocationRegistry(None, ""),
        native_session_affinity_key="trend-scope-work",
    )

    request = factory(
        task, _attempt(task), _context(task), events=_events(task)
    )

    assert request.metadata["native_session_affinity_key"] == "trend-scope-work"


@pytest.mark.parametrize("value", ("", " ", "x" * 257, 42))
def test_factory_rejects_invalid_native_session_affinity_key(value):
    with pytest.raises(ValueError, match="native_session_affinity_key"):
        TaskExecutionRequestFactory(
            location_registry=LocationRegistry(None, ""),
            native_session_affinity_key=value,
        )


def test_factory_pins_project_execution_to_verified_checkout():
    checkout_id = uuid4()
    task = _task(project_id="trendscope", checkout_id=str(checkout_id))
    registry = LocationRegistry(checkout_id, "C:/projects/trendscope")
    request = TaskExecutionRequestFactory(location_registry=registry)(
        task,
        _attempt(task),
        _context(task, str(checkout_id)),
        events=_events(task),
    )

    assert request.project_id == "trendscope"
    assert request.checkout_id == str(checkout_id)
    assert request.metadata["cwd"] == "C:/projects/trendscope"
    delivered = request.render_prompt()
    assert "Project ID: trendscope" in delivered
    assert f"Verified checkout ID: {checkout_id}" in delivered
    assert registry.calls == [("trendscope", checkout_id)]


def test_factory_rejects_missing_durable_approval():
    task = _task()
    factory = TaskExecutionRequestFactory(location_registry=LocationRegistry(None, ""))

    with pytest.raises(TaskExecutionRequestFactoryError, match="explicit approval"):
        factory(task, _attempt(task), _context(task), events=())


def test_factory_rejects_approval_for_a_different_task_request():
    task = _task()
    changed = _task()
    changed = TaskRecord(
        request=TaskRequest(request="A different task."),
        id=task.id,
        status="ready",
    )
    events = _events(task)
    factory = TaskExecutionRequestFactory(location_registry=LocationRegistry(None, ""))

    with pytest.raises(TaskExecutionRequestFactoryError, match="stale"):
        factory(changed, _attempt(changed), _context(changed), events=events)


def test_factory_rejects_project_context_that_does_not_match_task():
    checkout_id = uuid4()
    task = _task(project_id="trendscope", checkout_id=str(checkout_id))
    factory = TaskExecutionRequestFactory(
        location_registry=LocationRegistry(checkout_id, "C:/projects/trendscope")
    )

    with pytest.raises(TaskExecutionRequestFactoryError, match="checkout identity"):
        factory(
            task,
            _attempt(task),
            _context(task, str(uuid4())),
            events=_events(task),
        )



def test_worker_passes_context_and_persisted_events_to_aware_request_factory():
    task = _task()
    attempt = _attempt(task)
    context = _context(task)
    events = _events(task)
    calls = []

    def request_factory(current_task, current_attempt, *, context_result, events):
        calls.append((current_task, current_attempt, context_result, events))
        return "request"

    worker = HarnessWorker.__new__(HarnessWorker)
    worker._request_factory = request_factory

    result = worker._invoke_request_factory(task, attempt, context, events)

    assert result == "request"
    assert calls == [(task, attempt, context, events)]


def test_worker_preserves_legacy_two_argument_request_factory():
    task = _task()
    attempt = _attempt(task)
    calls = []

    def request_factory(current_task, current_attempt):
        calls.append((current_task, current_attempt))
        return "request"

    worker = HarnessWorker.__new__(HarnessWorker)
    worker._request_factory = request_factory

    result = worker._invoke_request_factory(task, attempt, _context(task), ())

    assert result == "request"
    assert calls == [(task, attempt)]



def test_worker_passes_approved_events_to_context_builder():
    task = _task()
    events = _events(task)
    calls = []

    def context_builder(current_task, *, events):
        calls.append((current_task, events))
        return _context(current_task)

    worker = HarnessWorker.__new__(HarnessWorker)
    worker._context_builder = context_builder

    result = worker._invoke_context_builder(task, events)

    assert result.task_id == task.id
    assert calls == [(task, events)]



def test_factory_revalidates_project_resource_compatibility_before_dispatch():
    task = _task()
    calls = []
    factory = TaskExecutionRequestFactory(
        location_registry=LocationRegistry(None, ""),
        project_resource_compatibility_validator=(
            lambda current_task, harness_id: calls.append((current_task.id, harness_id))
        ),
    )

    factory(task, _attempt(task), _context(task), events=_events(task))

    assert calls == [(task.id, "codex")]


def test_factory_blocks_dispatch_when_project_resource_compatibility_changed():
    task = _task()

    def reject(current_task, harness_id):
        raise RuntimeError("resource no longer supports selected harness")

    factory = TaskExecutionRequestFactory(
        location_registry=LocationRegistry(None, ""),
        project_resource_compatibility_validator=reject,
    )

    with pytest.raises(
        TaskExecutionRequestFactoryError,
        match="compatibility changed or failed validation",
    ):
        factory(task, _attempt(task), _context(task), events=_events(task))


def test_factory_rejects_non_callable_project_resource_compatibility_validator():
    with pytest.raises(TypeError, match="must be callable"):
        TaskExecutionRequestFactory(
            location_registry=LocationRegistry(None, ""),
            project_resource_compatibility_validator="invalid",
        )
