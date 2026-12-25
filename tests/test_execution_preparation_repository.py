from datetime import datetime, timezone
from uuid import UUID

import pytest

from core.orchestrator.models import AttemptStatus, ExecutionAttempt
from core.orchestrator.repositories import PostgresTaskRepository
from core.orchestrator.state_machine import InvalidTaskTransition


TASK_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")


class Cursor:
    def __init__(self, status="planning", version=7):
        self.status = status
        self.version = version
        self.sql = ""
        self.calls = []
        self.rowcount = -1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.sql = " ".join(sql.split())
        self.calls.append((self.sql, params))
        self.rowcount = 1 if self.sql.startswith(("INSERT", "UPDATE")) else -1

    def fetchone(self):
        if "SELECT status, version" in self.sql:
            return (self.status, self.version)
        if "MAX(attempt_number)" in self.sql:
            # The repository query returns COALESCE(MAX(...), 0) + 1.
            return (2,)
        if "MAX(sequence)" in self.sql:
            return (3,)
        return None


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


class Database:
    def __init__(self, cursor):
        self.cursor = cursor
        self.purposes = []

    def connect(self, *, purpose):
        self.purposes.append(purpose)
        return Connection(self.cursor)


def make_repository(cursor):
    repository = PostgresTaskRepository.__new__(PostgresTaskRepository)
    repository.database = Database(cursor)
    repository._schema = '"public"'
    return repository


def make_attempt():
    return ExecutionAttempt(
        task_id=str(TASK_ID),
        status=AttemptStatus.QUEUED,
        role_id="implementation",
        harness_id="codex",
        model_id="default",
        metadata={"plan_version": 1, "route_score": 0.9},
    )


def test_prepare_execution_atomically_inserts_attempt_and_readies_task():
    cursor = Cursor()
    repository = make_repository(cursor)

    attempt = make_attempt()
    result = repository.prepare_execution(
        attempt,
        expected_version=7,
        actor="orchestrator",
        reason="plan selected",
    )

    assert result is attempt
    assert repository.database.purposes == ["attempt.prepare"]
    sql = [statement for statement, _ in cursor.calls]
    assert any(statement.startswith("INSERT INTO") and "frank_execution_attempts" in statement for statement in sql)
    assert any(statement.startswith("UPDATE") and "status = %s" in statement for statement in sql)
    assert any(statement.startswith("INSERT INTO") and "frank_task_events" in statement for statement in sql)

    task_update = next(params for statement, params in cursor.calls if statement.startswith("UPDATE"))
    assert task_update[0] == "ready"
    assert task_update[1] == 2
    assert task_update[2] == str(attempt.id)
    assert task_update[5] == str(TASK_ID)
    assert task_update[6] == 7

    event_insert = next(params for statement, params in cursor.calls if "frank_task_events" in statement and statement.startswith("INSERT"))
    assert event_insert[3] == "execution.prepared"
    assert event_insert[5] == "planning"
    assert event_insert[6] == "ready"


def test_prepare_execution_rejects_non_planning_task_before_inserting():
    cursor = Cursor(status="created")
    repository = make_repository(cursor)

    with pytest.raises(InvalidTaskTransition):
        repository.prepare_execution(
            make_attempt(),
            expected_version=7,
        )

    assert not any(statement.startswith("INSERT") for statement, _ in cursor.calls)


def test_prepare_execution_rejects_stale_task_version():
    cursor = Cursor(version=8)
    repository = make_repository(cursor)

    from core.orchestrator.repositories import ConcurrentTaskUpdateError

    with pytest.raises(ConcurrentTaskUpdateError):
        repository.prepare_execution(
            make_attempt(),
            expected_version=7,
        )

    assert not any(statement.startswith("INSERT") for statement, _ in cursor.calls)


def test_prepare_execution_requires_queued_attempt():
    cursor = Cursor()
    repository = make_repository(cursor)
    attempt = make_attempt()
    attempt = ExecutionAttempt(
        task_id=str(TASK_ID),
        status=AttemptStatus.RUNNING,
        role_id="implementation",
        harness_id="codex",
        model_id="default",
        started_at=datetime.now(timezone.utc),
    )

    with pytest.raises(ValueError, match="QUEUED"):
        repository.prepare_execution(attempt, expected_version=7)

    assert cursor.calls == []
