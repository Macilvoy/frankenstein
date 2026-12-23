from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

from core.credentials.broker_dispatch import BrokerOperationRegistration
from core.credentials.broker_protocol import BrokerRequest
from core.credentials.broker_service import create_broker_invocation_service
from core.orchestrator.models import AttemptStatus, TaskStatus


class SnapshotRepository:
    def __init__(self, task, attempt):
        self.task = task
        self.attempt = attempt
        self.selectors = []

    def get_broker_execution_snapshot(self, task_id, attempt_id):
        self.selectors.append((task_id, attempt_id))
        return self.task, self.attempt


class RecordingHandler:
    def __init__(self):
        self.contexts = []

    def execute(self, arguments, *, context):
        self.contexts.append(context)
        return {"accepted": True, "argument_count": len(arguments)}


def test_composition_helper_builds_immutable_dispatch_from_persisted_context():
    task_id = "task-123"
    attempt_id = "attempt-456"
    task = SimpleNamespace(
        id=task_id,
        status=TaskStatus.EXECUTING,
        current_attempt_id=attempt_id,
        request=SimpleNamespace(project_id="project-789"),
    )
    attempt = SimpleNamespace(
        task_id=task_id,
        role_id="developer",
        harness_id="hermes",
        status=AttemptStatus.RUNNING,
        metadata={
            "dispatch_state": "started",
            "harness_execution_id": "execution-abc",
        },
    )
    repository = SnapshotRepository(task, attempt)
    handler = RecordingHandler()
    service = create_broker_invocation_service(
        repository=repository,
        requester_id="frankenstein-worker-01",
        requester_kind="system",
        registrations=(
            BrokerOperationRegistration(
                "test.execution.boundary.v1", handler,
            ),
        ),
    )

    request = BrokerRequest(
        request_id=str(uuid4()),
        operation_id="test.execution.boundary.v1",
        arguments={},
    )
    response = service.invoke(
        request, task_id=task_id, attempt_id=attempt_id,
    )

    assert response.outcome == "success"
    assert response.result == {"accepted": True, "argument_count": 0}
    assert repository.selectors == [(task_id, attempt_id)]
    assert len(handler.contexts) == 1
    context = handler.contexts[0]
    assert context.execution_id == "execution-abc"
    assert context.task_id == task_id
    assert context.project_id == "project-789"
    assert context.role == "developer"
    assert context.harness == "hermes"
    assert context.requester_id == "frankenstein-worker-01"
    assert context.requester_kind == "system"


def test_composition_helper_does_not_register_untrusted_duplicate_operations():
    handler = RecordingHandler()
    try:
        create_broker_invocation_service(
            repository=SnapshotRepository(None, None),
            requester_id="frankenstein-worker-01",
            registrations=(
                BrokerOperationRegistration("test.operation.one", handler),
                BrokerOperationRegistration("test.operation.one", handler),
            ),
        )
    except ValueError as exc:
        assert "Duplicate broker operation ID" in str(exc)
    else:
        raise AssertionError("duplicate operation registration must fail")
