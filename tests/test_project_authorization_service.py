from types import SimpleNamespace

import pytest

from core.orchestrator.models import TaskRequest
from core.orchestrator.service import OrchestrationService, OrchestrationServiceError


class Resolver:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.requests = []

    def authorize_request(self, request):
        self.requests.append(request)
        if not self.allowed:
            raise PermissionError("denied")
        return object()


class Repository:
    def __init__(self, task=None):
        self.task = task
        self.created = []

    def create_task(self, task):
        self.created.append(task)
        return task

    def get_task(self, task_id):
        return self.task


class Workers:
    def __init__(self):
        self.claim_calls = 0

    def claim_ready_task(self, *args, **kwargs):
        self.claim_calls += 1


def make_task():
    return SimpleNamespace(
        id="task-1",
        request=TaskRequest(
            request="inspect",
            project_id="project-a",
            checkout_id="00000000-0000-0000-0000-000000000001",
        ),
    )


def test_project_authorization_precedes_task_creation():
    resolver = Resolver(allowed=False)
    repository = Repository()
    service = OrchestrationService(
        task_repository=repository,
        project_authorization_resolver=resolver,
    )

    with pytest.raises(OrchestrationServiceError, match="Project authorization failed"):
        service.create_task(TaskRequest(request="inspect", project_id="project-a"))

    assert repository.created == []
    assert len(resolver.requests) == 1


def test_project_authorization_is_rechecked_when_loading_task():
    resolver = Resolver(allowed=False)
    repository = Repository(make_task())
    service = OrchestrationService(
        task_repository=repository,
        project_authorization_resolver=resolver,
    )

    with pytest.raises(OrchestrationServiceError, match="Project authorization failed"):
        service.get_task("task-1")

    assert resolver.requests == [repository.task.request]


def test_project_authorization_disables_unscoped_worker_claims():
    resolver = Resolver()
    workers = Workers()
    service = OrchestrationService(
        task_repository=Repository(),
        worker_coordinator=workers,
        project_authorization_resolver=resolver,
    )

    with pytest.raises(OrchestrationServiceError, match="explicit project-scoped task"):
        service.claim_next_task(worker_id="worker-1")

    assert workers.claim_calls == 0


def test_project_authorization_rejects_invalid_resolver_contract():
    with pytest.raises(TypeError, match="project_authorization_resolver"):
        OrchestrationService(
            task_repository=Repository(),
            project_authorization_resolver=object(),
        )
