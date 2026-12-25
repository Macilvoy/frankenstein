from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.orchestrator.models import TaskStatus
from core.orchestrator.repositories import PostgresTaskRepository
from core.orchestrator.service import OrchestrationService


class _Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.query = None
        self.parameters = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, query, parameters):
        self.query = query
        self.parameters = parameters

    def fetchall(self):
        return self.rows


class _Connection:
    def __init__(self, rows):
        self._cursor = _Cursor(rows)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


class _Database:
    settings = SimpleNamespace(schema="public")

    def __init__(self, rows):
        self.connection = _Connection(rows)
        self.purposes = []

    @contextmanager
    def connect(self, *, purpose):
        self.purposes.append(purpose)
        yield self.connection


def _row(status="created"):
    now = datetime.now(timezone.utc)
    return (
        str(uuid4()),
        {"request": "Inspect the task workspace", "intended_outcome": ""},
        status,
        now,
        now,
        3,
        None,
        0,
        None,
    )


def test_postgres_task_repository_lists_newest_page_with_bounded_query():
    rows = [_row(), _row("ready")]
    database = _Database(rows)
    repository = PostgresTaskRepository(database)

    tasks = repository.list_tasks(limit=25)

    assert len(tasks) == 2
    assert tasks[0].request.request == "Inspect the task workspace"
    assert "ORDER BY updated_at DESC, id DESC LIMIT %s" in database.connection._cursor.query
    assert database.connection._cursor.parameters == (25,)
    assert database.purposes == ["task.read"]


def test_postgres_task_repository_filters_by_enum_state_and_rejects_bad_bounds():
    database = _Database([_row("created")])
    repository = PostgresTaskRepository(database)

    tasks = repository.list_tasks(limit=10, status=TaskStatus.CREATED)

    assert len(tasks) == 1
    assert "WHERE status = %s" in database.connection._cursor.query
    assert database.connection._cursor.parameters == ("created", 10)
    with pytest.raises(ValueError, match="between 1 and 500"):
        repository.list_tasks(limit=0)
    with pytest.raises(TypeError, match="TaskStatus"):
        repository.list_tasks(status="created")


def test_orchestration_service_delegates_task_discovery_and_validates_limit():
    expected = (_row(),)

    class Repository:
        def list_tasks(self, *, limit, status):
            assert limit == 12
            assert status is TaskStatus.READY
            return expected

    service = OrchestrationService(task_repository=Repository())

    assert service.list_tasks(limit=12, status=TaskStatus.READY) == expected
    with pytest.raises(ValueError, match="between 1 and 500"):
        service.list_tasks(limit=501)
