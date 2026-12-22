from __future__ import annotations

import hashlib
import json
from uuid import UUID

import pytest

from core.orchestrator.models import AttemptStatus
from core.orchestrator.repositories import PostgresTaskRepository, RepositoryError
from integrations.artifacts import HarnessArtifact


TASK_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
ATTEMPT_ID = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")


class Resolver:
    def authorize_request(self, request):
        assert request.project_id == "project-a"


class Cursor:
    def __init__(self, *, existing=(), attempt_status="succeeded"):
        self.sql = ""
        self.params = None
        self.rowcount = -1
        rows = existing.values() if isinstance(existing, dict) else existing
        self.existing = {item[0]: item for item in rows}
        self.attempt_status = attempt_status
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.sql = " ".join(sql.split())
        self.params = params
        self.rowcount = -1
        if "SELECT request FROM" in self.sql:
            self.rows = [(json.dumps({"request": "task", "project_id": "project-a"}),)]
        elif "SELECT status FROM" in self.sql:
            self.rows = [(self.attempt_status,)]
        elif "SELECT COUNT(*), COALESCE(SUM(size_bytes)" in self.sql:
            self.rows = [(len(self.existing), sum(row[3] for row in self.existing.values()))]
        elif self.sql.startswith("INSERT INTO") and "frank_execution_artifacts" in self.sql:
            artifact_id = params[2]
            if artifact_id in self.existing:
                self.rowcount = 0
            else:
                self.rowcount = 1
                self.existing[artifact_id] = (
                    params[2], params[3], params[4], params[5], params[6], params[7]
                )
        elif "SELECT task_id,name,media_type,size_bytes,sha256,content" in self.sql:
            item = self.existing.get(params[1])
            self.rows = [(str(TASK_ID), *item[1:])] if item else []
        elif "SELECT artifact_id,name,media_type,size_bytes,sha256,content" in self.sql:
            item = self.existing.get(params[2])
            self.rows = [item[:5] + (item[5],)] if item else []
        elif "SELECT artifact_id,name,media_type,size_bytes,sha256 FROM" in self.sql:
            self.rows = [item[:5] for item in self.existing.values()]
        else:
            self.rows = []

    def fetchone(self):
        return self.rows.pop(0) if self.rows else None

    def fetchall(self):
        rows, self.rows = self.rows, []
        return rows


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
        self.cursor_value = cursor

    def connect(self, *, purpose):
        return Connection(self.cursor_value)


def repository(cursor, *, authorized=True):
    instance = PostgresTaskRepository.__new__(PostgresTaskRepository)
    instance.database = Database(cursor)
    instance._schema = '"public"'
    instance._project_authorization = Resolver() if authorized else None
    return instance


def artifact(content=b"safe output", name="result.txt"):
    digest = hashlib.sha256(content).hexdigest()
    return HarnessArtifact.identify(name, "text/plain", len(content), digest), content


def test_artifact_storage_requires_project_authorization_before_database_access():
    cursor = Cursor()
    repo = repository(cursor, authorized=False)
    with pytest.raises(RepositoryError, match="authorization resolver"):
        repo.save_execution_artifacts(
            TASK_ID, ATTEMPT_ID, (artifact(),), status=AttemptStatus.SUCCEEDED
        )
    assert cursor.sql == ""


def test_artifact_storage_validates_terminal_status_and_content_before_writing():
    cursor = Cursor()
    repo = repository(cursor)
    item, content = artifact()
    with pytest.raises(ValueError, match="terminal"):
        repo.save_execution_artifacts(
            TASK_ID, ATTEMPT_ID, ((item, content),), status=AttemptStatus.RUNNING
        )
    invalid = (item, b"tampered")
    with pytest.raises(ValueError, match="size"):
        repo.save_execution_artifacts(
            TASK_ID, ATTEMPT_ID, (invalid,), status=AttemptStatus.SUCCEEDED
        )
    assert cursor.sql == ""


def test_artifact_storage_checks_attempt_status_and_writes_bound_content():
    cursor = Cursor()
    repo = repository(cursor)
    item, content = artifact()
    result = repo.save_execution_artifacts(
        TASK_ID, ATTEMPT_ID, ((item, content),), status=AttemptStatus.SUCCEEDED
    )
    assert result == (item,)
    assert "task_id, attempt_id, artifact_id" in cursor.sql
    assert cursor.params[0] == str(TASK_ID)
    assert cursor.params[1] == str(ATTEMPT_ID)
    assert cursor.params[2] == item.artifact_id
    assert cursor.params[7] == content


def test_artifact_list_and_read_are_separately_authorized_and_hash_verified():
    item, content = artifact()
    existing = {
        item.artifact_id: (
            item.artifact_id, item.name, item.media_type, item.size_bytes,
            item.sha256, content,
        )
    }
    cursor = Cursor(existing=existing)
    repo = repository(cursor)
    listed = repo.list_execution_artifacts(TASK_ID, ATTEMPT_ID)
    assert listed == (item,)
    loaded = repo.get_execution_artifact(TASK_ID, ATTEMPT_ID, item.artifact_id)
    assert loaded == (item, content)


def test_artifact_read_detects_persisted_content_tampering():
    item, _ = artifact()
    existing = {
        item.artifact_id: (
            item.artifact_id, item.name, item.media_type, item.size_bytes,
            item.sha256, b"tampered content",
        )
    }
    repo = repository(Cursor(existing=existing))
    with pytest.raises(ValueError, match="size"):
        repo.get_execution_artifact(TASK_ID, ATTEMPT_ID, item.artifact_id)


def test_artifact_storage_rejects_attempt_status_mismatch():
    cursor = Cursor(attempt_status="failed")
    repo = repository(cursor)
    with pytest.raises(RepositoryError, match="does not match"):
        repo.save_execution_artifacts(
            TASK_ID, ATTEMPT_ID, (artifact(),), status=AttemptStatus.SUCCEEDED
        )


def test_artifact_list_and_read_fail_closed_without_project_resolver():
    item, _ = artifact()
    existing = {
        item.artifact_id: (
            item.artifact_id, item.name, item.media_type, item.size_bytes,
            item.sha256, b"safe output",
        )
    }
    repo = repository(Cursor(existing=existing), authorized=False)
    with pytest.raises(RepositoryError, match="authorization resolver"):
        repo.list_execution_artifacts(TASK_ID, ATTEMPT_ID)
    with pytest.raises(RepositoryError, match="authorization resolver"):
        repo.get_execution_artifact(TASK_ID, ATTEMPT_ID, item.artifact_id)


def test_artifact_batch_rejects_duplicate_ids_and_count_overflow_before_database():
    cursor = Cursor()
    repo = repository(cursor)
    item = artifact()
    with pytest.raises(ValueError, match="duplicate"):
        repo.save_execution_artifacts(
            TASK_ID, ATTEMPT_ID, (item, item), status=AttemptStatus.SUCCEEDED
        )
    items = tuple(artifact(name=f"result-{index}.txt") for index in range(101))
    with pytest.raises(ValueError, match="excessive"):
        repo.save_execution_artifacts(
            TASK_ID, ATTEMPT_ID, items, status=AttemptStatus.SUCCEEDED
        )
    assert cursor.sql == ""


def test_execution_result_table_is_allowlisted_but_arbitrary_tables_are_not():
    repo = repository(Cursor())
    assert repo._table("frank_execution_results") == '"public".frank_execution_results'
    with pytest.raises(ValueError, match="Unknown repository table"):
        repo._table("frank_unapproved_table")
