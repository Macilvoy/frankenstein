from __future__ import annotations

import hashlib
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core.orchestrator.models import TaskResourceReference
from core.orchestrator.repositories import PostgresTaskRepository, RepositoryError


class _Cursor:
    def __init__(self, rows):
        self.rows = rows
        self.query = None

    def execute(self, query, params=None):
        self.query = query

    def fetchall(self):
        return self.rows

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Connection:
    def __init__(self, rows):
        self.cursor_instance = _Cursor(rows)

    def cursor(self):
        return self.cursor_instance

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _Database:
    settings = SimpleNamespace(schema="public")

    def __init__(self, rows):
        self.rows = rows
        self.purposes = []

    @contextmanager
    def connect(self, *, purpose):
        self.purposes.append(purpose)
        yield _Connection(self.rows)


def _pin():
    content = "Pinned task resource."
    return {
        "id": "task.workflow",
        "type": "workflow",
        "version": "1.0.0",
        "checksum": hashlib.sha256(content.encode()).hexdigest(),
    }


def _repository(rows):
    database = _Database(rows)
    return PostgresTaskRepository(database), database


def test_task_resource_reference_inventory_returns_only_task_ids_and_pins():
    repository, database = _repository([
        ("task-001", {
            "request": "private task description",
            "task_resources": [_pin()],
        }),
        ("task-002", {
            "request": "another private description",
            "task_resources": [],
        }),
    ])

    result = repository.list_task_resource_references()

    assert result == (
        ("task-001", (TaskResourceReference(**_pin()),)),
        ("task-002", ()),
    )
    assert database.purposes == ["task.resource.retention.inventory"]
    assert "private" not in repr(result)


def test_task_resource_reference_inventory_fails_closed_on_malformed_request():
    repository, _ = _repository([("task-001", {"task_resources": "not-a-list"})])

    with pytest.raises(RepositoryError, match="inventory failed"):
        repository.list_task_resource_references()


def test_task_resource_reference_inventory_fails_closed_on_invalid_pin():
    repository, _ = _repository([("task-001", {
        "request": "private",
        "task_resources": [{"id": "bad", "type": "unknown", "version": "1", "checksum": "x"}],
    })])

    with pytest.raises(RepositoryError, match="inventory failed"):
        repository.list_task_resource_references()
