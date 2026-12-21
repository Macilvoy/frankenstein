from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.credentials.broker_context import (
    PersistedBrokerExecutionContextFactory,
)
from core.credentials.broker_dispatch import (
    BrokerDispatcher,
    BrokerOperationRegistration,
    BrokerOperationRegistry,
)
from core.credentials.broker_protocol import BrokerRequest
from core.credentials.broker_service import BrokerInvocationService
from core.orchestrator.models import AttemptStatus, TaskStatus


class Repository:
    def __init__(self, *, active=True):
        self.active = active
        self.task = SimpleNamespace(
            id="task-1",
            status=TaskStatus.EXECUTING,
            current_attempt_id="attempt-1",
            request=SimpleNamespace(project_id="project-a"),
        )
        self.attempt = SimpleNamespace(
            id="attempt-1",
            task_id="task-1",
            status=AttemptStatus.RUNNING if active else AttemptStatus.FAILED,
            role_id="reviewer",
            harness_id="codex",
            metadata={
                "dispatch_state": "started",
                "harness_execution_id": "native-execution-1",
            },
        )
        self.calls = 0

    def get_broker_execution_snapshot(self, task_id, attempt_id):
        self.calls += 1
        task = self.task if task_id == self.task.id else None
        attempt = (
            self.attempt
            if task_id == self.attempt.task_id and attempt_id == self.attempt.id
            else None
        )
        return task, attempt


class Handler:
    def __init__(self):
        self.calls = []

    def execute(self, arguments, *, context):
        self.calls.append((dict(arguments), context))
        return {"project": context.project_id, "execution": context.execution_id}


def make_service(*, active=True):
    repository = Repository(active=active)
    factory = PersistedBrokerExecutionContextFactory(
        repository=repository,
        requester_id="worker-01",
        requester_kind="system",
    )
    handler = Handler()
    registry = BrokerOperationRegistry((
        BrokerOperationRegistration("example.operation.v1", handler),
    ))
    service = BrokerInvocationService(
        context_factory=factory,
        dispatcher=BrokerDispatcher(registry),
    )
    request = BrokerRequest(
        request_id=str(uuid4()),
        operation_id="example.operation.v1",
        arguments={"mode": "read"},
    )
    return service, repository, handler, request


def test_invocation_binds_context_from_atomic_persisted_snapshot():
    service, repository, handler, request = make_service()

    response = service.invoke(
        request, task_id="task-1", attempt_id="attempt-1"
    )

    assert response.outcome == "success"
    assert dict(response.result) == {
        "project": "project-a",
        "execution": "native-execution-1",
    }
    assert repository.calls == 1
    assert len(handler.calls) == 1
    arguments, context = handler.calls[0]
    assert arguments == {"mode": "read"}
    assert context.requester_id == "worker-01"
    assert context.harness == "codex"


@pytest.mark.parametrize(
    "task_id,attempt_id",
    [("unknown-task", "attempt-1"), ("task-1", "unknown-attempt")],
)
def test_context_binding_failure_never_invokes_handler(task_id, attempt_id):
    service, repository, handler, request = make_service()

    response = service.invoke(
        request, task_id=task_id, attempt_id=attempt_id
    )

    assert response.outcome == "error"
    assert response.error_code == "execution_context_unavailable"
    assert repository.calls == 1
    assert handler.calls == []


def test_inactive_attempt_is_rejected_before_operation_dispatch():
    service, _, handler, request = make_service(active=False)

    response = service.invoke(
        request, task_id="task-1", attempt_id="attempt-1"
    )

    assert response.outcome == "error"
    assert response.error_code == "execution_context_unavailable"
    assert handler.calls == []


def test_service_is_immutable_and_requires_validated_request():
    service, _, _, request = make_service()
    with pytest.raises(AttributeError, match="immutable"):
        service._dispatcher = None
    with pytest.raises(TypeError, match="BrokerRequest"):
        service.invoke({}, task_id="task-1", attempt_id="attempt-1")
