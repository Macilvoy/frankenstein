from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.credentials.broker_context import (
    BrokerExecutionContext,
    BrokerExecutionContextError,
    PersistedBrokerExecutionContextFactory,
)
from core.orchestrator.models import AttemptStatus, TaskStatus


class Repository:
    def __init__(self, task, attempts):
        self.task = task
        self.attempts = attempts

    def get_broker_execution_snapshot(self, task_id, attempt_id):
        task = self.task if self.task and self.task.id == task_id else None
        attempt = next(
            (
                item for item in self.attempts
                if item.id == attempt_id and item.task_id == task_id
            ),
            None,
        )
        return task, attempt


def state(
    *,
    task_status=TaskStatus.EXECUTING,
    current_attempt_id="attempt-1",
    attempt_status=AttemptStatus.RUNNING,
    dispatch_state="started",
    execution_id="native-execution-1",
    project_id="project-a",
    role_id="reviewer",
    harness_id="codex",
):
    task = SimpleNamespace(
        id="task-1",
        status=task_status,
        current_attempt_id=current_attempt_id,
        request=SimpleNamespace(project_id=project_id),
    )
    attempt = SimpleNamespace(
        id="attempt-1",
        task_id="task-1",
        status=attempt_status,
        role_id=role_id,
        harness_id=harness_id,
        metadata={
            "dispatch_state": dispatch_state,
            "harness_execution_id": execution_id,
        },
    )
    return task, attempt


def factory(task, attempt):
    return PersistedBrokerExecutionContextFactory(
        repository=Repository(task, [attempt]),
        requester_id="worker-01",
        requester_kind="system",
    )


def test_context_is_built_only_from_persisted_execution_state():
    task, attempt = state()
    result = factory(task, attempt).build(
        task_id="task-1", attempt_id="attempt-1"
    )

    assert result.execution_id == "native-execution-1"
    assert result.task_id == "task-1"
    assert result.project_id == "project-a"
    assert result.role == "reviewer"
    assert result.harness == "codex"
    assert result.requester_id == "worker-01"
    assert result.requester_kind == "system"


def test_context_is_immutable():
    task, attempt = state()
    result = factory(task, attempt).build(
        task_id="task-1", attempt_id="attempt-1"
    )
    with pytest.raises(AttributeError):
        result.project_id = "attacker-project"


@pytest.mark.parametrize(
    "overrides,code",
    [
        ({"task_status": TaskStatus.READY}, "task_not_executing"),
        ({"current_attempt_id": "other-attempt"}, "attempt_not_current"),
        ({"attempt_status": AttemptStatus.FAILED}, "attempt_not_active"),
        ({"attempt_status": AttemptStatus.QUEUED}, "attempt_not_active"),
        ({"dispatch_state": "ambiguous"}, "dispatch_not_confirmed"),
        ({"dispatch_state": "starting"}, "dispatch_not_confirmed"),
        ({"execution_id": None}, "execution_identity_unavailable"),
        ({"project_id": None}, "invalid_persisted_execution_identity"),
        ({"role_id": None}, "invalid_persisted_execution_identity"),
        ({"harness_id": None}, "invalid_persisted_execution_identity"),
    ],
)
def test_context_fails_closed_for_untrusted_or_incomplete_state(overrides, code):
    task, attempt = state(**overrides)
    with pytest.raises(BrokerExecutionContextError, match=code):
        factory(task, attempt).build(task_id="task-1", attempt_id="attempt-1")


def test_context_rejects_unknown_task_or_attempt():
    task, attempt = state()
    context_factory = factory(task, attempt)

    with pytest.raises(BrokerExecutionContextError, match="task_not_found"):
        context_factory.build(task_id="other-task", attempt_id="attempt-1")
    with pytest.raises(BrokerExecutionContextError, match="attempt_not_found"):
        context_factory.build(task_id="task-1", attempt_id="other-attempt")


def test_factory_does_not_accept_caller_identity_overrides():
    task, attempt = state()
    context_factory = factory(task, attempt)

    with pytest.raises(TypeError):
        context_factory.build(
            task_id="task-1",
            attempt_id="attempt-1",
            project_id="attacker-project",
        )
