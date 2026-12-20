"""Opt-in live PostgreSQL integration tests for project authorization locks.

Run with the same isolated credential-backed PostgreSQL setup as the worker
integration tests:

    $env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
    .\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_live_postgres_project_authorization_integration.py

Each test uses a fresh disposable schema.
"""

from __future__ import annotations

import json
import os
import sys
import warnings
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from uuid import uuid4

import pytest

from core.orchestrator.bootstrap import create_local_database_runtime
from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.migrations import apply_migrations
from core.orchestrator.models import TaskStatus
from core.orchestrator.repositories import PostgresTaskRepository, RepositoryError


pytestmark = pytest.mark.skipif(
    os.environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)


@pytest.fixture(scope="module")
def live_database():
    pytest.importorskip("psycopg")
    configured = create_local_database_runtime()
    schema = f"frank_auth_it_{uuid4().hex[:18]}"
    database = DatabaseRuntime(
        settings=replace_database_schema(configured.settings, schema),
        connection_factory=configured.connection_factory,
    )
    try:
        apply_migrations(database)
        yield database
    finally:
        # Preserve the setup/test exception. A failed cleanup connection must
        # never replace the original failure and hide its actual location.
        active_exception = sys.exc_info()[0] is not None
        try:
            with database.connect(purpose="orchestration.migrations") as connection:
                with connection.cursor() as cursor:
                    cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        except Exception as exc:
            message = (
                "Could not clean up the isolated project-authorization schema "
                f"({type(exc).__name__})."
            )
            if active_exception:
                warnings.warn(message, RuntimeWarning, stacklevel=2)
            else:
                pytest.fail(message)


def replace_database_schema(settings, schema):
    from dataclasses import replace
    return replace(settings, schema=schema)


def insert_task(database):
    task_id = uuid4()
    now = datetime.now(timezone.utc)
    request = {
        "request": "live PostgreSQL project authorization integration test",
        "intended_outcome": "",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": "integration-project",
        "checkout_id": str(uuid4()),
        "user_constraints": [],
        "authorization_requirements": [],
    }
    with database.connect(purpose="task.create") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_tasks (
                    id, status, request, state, version, attempt_count,
                    current_attempt_id, created_at, updated_at
                ) VALUES (%s, 'ready', %s::jsonb, '{{}}'::jsonb, 0, 0, NULL, %s, %s)
                """,
                (str(task_id), json.dumps(request), now, now),
            )
    return task_id


class BlockingResolver:
    def __init__(self, *, allowed=True, entered=None, release=None):
        self.allowed = allowed
        self.entered = entered
        self.release = release

    def authorize_request(self, request):
        assert request.project_id == "integration-project"
        if self.entered is not None:
            self.entered.set()
        if self.release is not None and not self.release.wait(timeout=15):
            raise TimeoutError("Test did not release the authorization barrier.")
        if not self.allowed:
            raise PermissionError("project denied")
        return object()


def test_task_row_lock_is_held_while_project_authorization_runs(live_database):
    import psycopg

    task_id = insert_task(live_database)
    entered = Event()
    release = Event()
    repository = PostgresTaskRepository(
        live_database,
        project_authorization_resolver=BlockingResolver(
            entered=entered, release=release
        ),
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(repository.get_task, task_id)
        try:
            assert entered.wait(timeout=10), "Authorization resolver was not called."
            with live_database.connect(purpose="test.concurrent_lock_probe") as connection:
                with connection.cursor() as cursor:
                    with pytest.raises(psycopg.errors.LockNotAvailable):
                        cursor.execute(
                            f"""
                            SELECT id
                            FROM "{live_database.settings.schema}".frank_tasks
                            WHERE id = %s
                            FOR UPDATE NOWAIT
                            """,
                            (str(task_id),),
                        )
        finally:
            release.set()

        task = future.result(timeout=15)

    assert task.id == str(task_id)


def test_denied_project_authorization_leaves_task_and_events_unchanged(live_database):
    task_id = insert_task(live_database)
    repository = PostgresTaskRepository(
        live_database,
        project_authorization_resolver=BlockingResolver(allowed=False),
    )

    with pytest.raises(RepositoryError, match="Project authorization failed"):
        repository.transition(
            task_id,
            expected_version=0,
            target=TaskStatus.FAILED,
            reason="integration authorization denial",
        )

    with live_database.connect(purpose="test.authorization_state_check") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT status, version
                FROM "{live_database.settings.schema}".frank_tasks
                WHERE id = %s
                """,
                (str(task_id),),
            )
            task_row = cursor.fetchone()
            cursor.execute(
                f"""
                SELECT COUNT(*)
                FROM "{live_database.settings.schema}".frank_task_events
                WHERE task_id = %s
                """,
                (str(task_id),),
            )
            event_count = cursor.fetchone()[0]

    assert task_row == ("ready", 0)
    assert event_count == 0
