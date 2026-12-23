"""Opt-in live PostgreSQL acceptance tests for durable Control operations.

Run on the Windows development host with:
    $env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
    .\\.venv\\Scripts\\python.exe -m pytest -q tests\\test_live_postgres_control_operations.py

Each module run uses a fresh disposable schema; tests use unique operation and event IDs within it.
"""
from __future__ import annotations

import os
import sys
import warnings
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from core.control.contracts import ControlOperation
from core.control.store import (
    ControlOperationConflict,
    ControlOperationNotFound,
    PostgresControlStore,
)
from core.orchestrator.bootstrap import create_local_database_runtime
from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.migrations import apply_migrations


pytestmark = pytest.mark.skipif(
    os.environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)


@pytest.fixture(scope="module")
def live_database():
    pytest.importorskip("psycopg")
    configured = create_local_database_runtime()
    schema = f"frank_control_it_{uuid4().hex[:18]}"
    database = DatabaseRuntime(
        settings=replace(configured.settings, schema=schema),
        connection_factory=configured.connection_factory,
    )
    try:
        apply_migrations(database)
        yield database
    finally:
        active_exception = sys.exc_info()[0] is not None
        try:
            with database.connect(purpose="orchestration.migrations") as connection:
                with connection.cursor() as cursor:
                    cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        except Exception as exc:
            message = (
                "Could not clean up the isolated Control-operation schema "
                f"({type(exc).__name__})."
            )
            if active_exception:
                warnings.warn(message, RuntimeWarning, stacklevel=2)
            else:
                pytest.fail(message)


def _operation(operation_id: str) -> ControlOperation:
    return ControlOperation(
        operation_id=operation_id,
        operation_type="services.start",
        state="queued",
        submitted_at=datetime.now(timezone.utc),
        request_context={"identifier": "postgresql"},
    )


def test_live_atomic_running_creation_and_snapshot_consistent_reconnect(live_database):
    store = PostgresControlStore(live_database)
    running = store.create_running_operation(
        _operation("op-live-running"),
        queued_event_id="evt-live-queued",
        running_event_id="evt-live-running",
    )

    snapshot, events = store.reconnect_operation(
        "op-live-running", after_sequence=0, limit=1,
    )

    assert running.state == "running"
    assert running.version == 2
    assert snapshot.state == "running"
    assert snapshot.version == 2
    assert [event.sequence for event in events] == [1, 2]
    assert [event.event_type for event in events] == [
        "operation.queued", "operation.running",
    ]
    with pytest.raises(ValueError, match="ahead of the operation event stream"):
        store.reconnect_operation("op-live-running", after_sequence=3, limit=10)
    with pytest.raises(ValueError, match="ahead of the operation event stream"):
        store.list_events("op-live-running", after_sequence=3, limit=10)


def test_live_atomic_running_creation_rolls_back_snapshot_and_first_event_on_second_event_failure(live_database):
    import psycopg

    store = PostgresControlStore(live_database)
    store.create_operation(
        _operation("op-live-existing"),
        event_id="evt-live-collision",
    )

    with pytest.raises(psycopg.errors.UniqueViolation):
        store.create_running_operation(
            _operation("op-live-rollback"),
            queued_event_id="evt-live-new-queued",
            running_event_id="evt-live-collision",
        )

    with pytest.raises(ControlOperationNotFound):
        store.get_operation("op-live-rollback")
    assert [event.event_id for event in store.list_events(
        "op-live-existing", after_sequence=0, limit=10,
    )] == ["evt-live-collision"]


def test_live_operation_exclusive_lock_is_session_scoped_nonblocking_and_namespaced(live_database):
    store = PostgresControlStore(live_database)

    with store.operation_exclusive_lock("op-live-lock"):
        with pytest.raises(ControlOperationConflict):
            with store.operation_exclusive_lock("op-live-lock"):
                pytest.fail("A second PostgreSQL session acquired the same operation lock")
        # A different operation has an independent advisory-lock key.
        with store.operation_exclusive_lock("op-live-other"):
            pass

    # Releasing the first context makes the operation available again.
    with store.operation_exclusive_lock("op-live-lock"):
        pass


def test_live_atomic_running_creation_rejects_noninitial_version(live_database):
    store = PostgresControlStore(live_database)
    invalid = ControlOperation(
        operation_id="op-live-invalid-version",
        operation_type="services.start",
        state="queued",
        submitted_at=datetime.now(timezone.utc),
        version=7,
        request_context={"identifier": "postgresql"},
    )

    with pytest.raises(ValueError, match="version 1"):
        store.create_running_operation(
            invalid,
            queued_event_id="evt-live-invalid-queued",
            running_event_id="evt-live-invalid-running",
        )

    with pytest.raises(ControlOperationNotFound):
        store.get_operation("op-live-invalid-version")


def test_live_advisory_lock_is_released_when_owning_postgres_connection_closes(live_database):
    store = PostgresControlStore(live_database)
    operation_id = "op-live-connection-loss"
    lock_key = (
        f"frankenstein.control.operation:"
        f"{live_database.settings.schema}:{operation_id}"
    )
    connection = live_database.connect(purpose="control.operation.exclusive_lock")
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
                (lock_key,),
            )
            assert cursor.fetchone()[0] is True
        connection.commit()

        with pytest.raises(ControlOperationConflict):
            with store.operation_exclusive_lock(operation_id):
                pytest.fail("A second session acquired a lock held by the first session")
    finally:
        connection.close()

    # PostgreSQL releases session locks when their owning connection closes.
    with store.operation_exclusive_lock(operation_id):
        pass


def test_live_terminal_transition_and_event_are_one_atomic_commit(live_database):
    import psycopg

    store = PostgresControlStore(live_database)
    store.create_operation(
        _operation("op-live-event-owner"),
        event_id="evt-live-terminal-collision",
    )
    running = store.create_running_operation(
        _operation("op-live-terminal-atomic"),
        queued_event_id="evt-live-terminal-queued",
        running_event_id="evt-live-terminal-running",
    )

    with pytest.raises(psycopg.errors.UniqueViolation):
        store.transition_operation(
            "op-live-terminal-atomic",
            target_state="succeeded",
            event_id="evt-live-terminal-collision",
            result={"ready": True},
            expected_version=running.version,
        )

    unchanged = store.get_operation("op-live-terminal-atomic")
    assert unchanged.state == "running"
    assert unchanged.version == 2
    assert [event.event_type for event in store.list_events(
        "op-live-terminal-atomic", after_sequence=0, limit=10,
    )] == ["operation.queued", "operation.running"]

    completed = store.transition_operation(
        "op-live-terminal-atomic",
        target_state="succeeded",
        event_id="evt-live-terminal-success",
        result={"ready": True},
        expected_version=running.version,
    )
    assert completed.state == "succeeded"
    assert completed.version == 3
    assert [event.event_type for event in store.list_events(
        "op-live-terminal-atomic", after_sequence=0, limit=10,
    )] == ["operation.queued", "operation.running", "operation.succeeded"]


def test_live_event_replay_rejects_unknown_operation(live_database):
    store = PostgresControlStore(live_database)
    with pytest.raises(ControlOperationNotFound):
        store.list_events("op-live-does-not-exist", after_sequence=0, limit=10)


@pytest.mark.parametrize(
    "event_type",
    [
        "operation.queued",
        "operation.running",
        "operation.progress",
        "operation.succeeded",
        "operation.failed",
        "operation.cancelled",
    ],
)
def test_live_generic_event_append_cannot_forge_lifecycle_state(live_database, event_type):
    store = PostgresControlStore(live_database)
    store.create_running_operation(
        _operation("op-live-forged-" + event_type.split(".")[-1]),
        queued_event_id="evt-live-forged-queued",
        running_event_id="evt-live-forged-running",
    )
    with pytest.raises(ValueError, match="Lifecycle events must be written"):
        store.append_event(
            "op-live-forged-" + event_type.split(".")[-1],
            event_id=f"evt-live-forged-{event_type.split('.')[-1]}",
            event_type=event_type,
        )
    snapshot = store.get_operation("op-live-forged-" + event_type.split(".")[-1])
    assert snapshot.state == "running"
    assert snapshot.version == 2
    assert [event.event_type for event in store.list_events(
        "op-live-forged-" + event_type.split(".")[-1], after_sequence=0, limit=10,
    )] == ["operation.queued", "operation.running"]
