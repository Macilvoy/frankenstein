from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core.orchestrator.controls import TaskControlError, TaskControlService
from core.orchestrator.repositories import PostgresTaskRepository, RepositoryError
from core.orchestrator.workers import WorkerCoordinationError, WorkerCoordinator


class Resolver:
    def __init__(self, allowed=False):
        self.allowed = allowed
        self.requests = []

    def authorize_request(self, request):
        self.requests.append(request)
        if not self.allowed:
            raise PermissionError("project denied")
        return object()


class Cursor:
    def __init__(self):
        self.executed = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, params=None):
        self.executed.append((query, params))

    def fetchone(self):
        return ({
            "request": "inspect",
            "project_id": "project-a",
            "checkout_id": "00000000-0000-0000-0000-000000000001",
        },)


class Connection:
    def __init__(self):
        self._cursor = Cursor()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


class Database:
    def __init__(self):
        self.settings = SimpleNamespace(schema="frankenstein")
        self.connection = Connection()
        self.purposes = []

    @contextmanager
    def connect(self, *, purpose):
        self.purposes.append(purpose)
        yield self.connection


def test_repository_direct_task_access_rechecks_project_authorization():
    database = Database()
    resolver = Resolver(allowed=False)
    repository = PostgresTaskRepository(
        database, project_authorization_resolver=resolver
    )

    with pytest.raises(RepositoryError, match="Project authorization failed"):
        repository.get_task("task-1")

    assert len(resolver.requests) == 1
    assert resolver.requests[0].project_id == "project-a"
    assert database.purposes == ["task.read"]
    assert len(database.connection._cursor.executed) == 1
    query = database.connection._cursor.executed[0][0]
    assert "FOR UPDATE" in query


def test_worker_direct_task_access_rechecks_project_authorization():
    database = Database()
    resolver = Resolver(allowed=False)
    workers = WorkerCoordinator(
        database, project_authorization_resolver=resolver
    )

    with pytest.raises(WorkerCoordinationError, match="Project authorization failed"):
        workers.heartbeat(SimpleNamespace(task_id="task-1", worker_id="worker", token="token"))

    assert len(resolver.requests) == 1
    assert database.purposes == ["worker.heartbeat"]
    assert len(database.connection._cursor.executed) == 1
    assert "FOR UPDATE" in database.connection._cursor.executed[0][0]


def test_worker_broad_operations_fail_closed_with_project_authorization():
    workers = WorkerCoordinator(
        Database(), project_authorization_resolver=Resolver(allowed=True)
    )

    with pytest.raises(WorkerCoordinationError, match="broad worker operations are disabled"):
        workers.claim_ready_task("worker-1")


def test_control_direct_task_access_rechecks_project_authorization():
    database = Database()
    resolver = Resolver(allowed=False)
    controls = TaskControlService(
        database, project_authorization_resolver=resolver
    )

    task_id = "00000000-0000-0000-0000-000000000001"
    with pytest.raises(TaskControlError, match="Project authorization failed"):
        controls.request(task_id, "pause")
    with pytest.raises(TaskControlError, match="Project authorization failed"):
        controls.resume(task_id)

    assert len(resolver.requests) == 2
    assert database.purposes == ["task.control.request", "task.resume"]
    assert len(database.connection._cursor.executed) == 2
    assert all("FOR UPDATE" in query for query, _ in database.connection._cursor.executed)


def test_components_accept_only_a_project_resolver_contract():
    database = Database()
    with pytest.raises(TypeError, match="project_authorization_resolver"):
        PostgresTaskRepository(database, project_authorization_resolver=object())
    with pytest.raises(TypeError, match="project_authorization_resolver"):
        WorkerCoordinator(database, project_authorization_resolver=object())
    with pytest.raises(TypeError, match="project_authorization_resolver"):
        TaskControlService(database, project_authorization_resolver=object())
