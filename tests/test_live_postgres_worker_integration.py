r"""Opt-in live PostgreSQL tests for worker leases and recovery.

Run against the configured local credential-backed database with:

    $env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
    .\.venv\Scripts\python.exe -m pytest -q tests\test_live_postgres_worker_integration.py

Every test uses a fresh, randomly named schema and drops only that schema.
The configured application schema and its data are never modified.
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.orchestrator.bootstrap import create_local_database_runtime
from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.migrations import apply_migrations
from core.orchestrator.repositories import PostgresTaskRepository
from core.orchestrator.workers import WorkerCoordinator
from integrations.contracts import ExecutionRecoveryCapability
from integrations.worker import HarnessWorker


pytestmark = pytest.mark.skipif(
    os.environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)


@pytest.fixture(scope="module")
def live_database():
    pytest.importorskip("psycopg")

    # Keep the configured credential resolver and connection factory intact,
    # but redirect every operation into a unique, disposable schema.
    configured = create_local_database_runtime()
    schema = f"frank_it_{uuid4().hex[:20]}"
    database = DatabaseRuntime(
        settings=replace(configured.settings, schema=schema),
        connection_factory=configured.connection_factory,
    )

    try:
        apply_migrations(database)
        yield database
    finally:
        # The schema name is generated locally and is never derived from
        # user input or configuration. Cleanup cannot target the app schema.
        try:
            with database.connect(purpose="orchestration.migrations") as connection:
                with connection.cursor() as cursor:
                    cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        except Exception as exc:
            pytest.fail(
                "Could not clean up the isolated PostgreSQL integration schema "
                f"({type(exc).__name__})."
            )


def _insert_task(database: DatabaseRuntime, *, status: str, attempt_id=None):
    task_id = uuid4()
    now = datetime.now(timezone.utc)
    request = {
        "request": "isolated live PostgreSQL worker integration test",
        "intended_outcome": "",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": None,
        "checkout_id": None,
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
                ) VALUES (%s, %s, %s::jsonb, '{{}}'::jsonb, 0, %s, %s, %s, %s)
                """,
                (
                    str(task_id),
                    status,
                    json.dumps(request),
                    1 if attempt_id else 0,
                    str(attempt_id) if attempt_id else None,
                    now,
                    now,
                ),
            )
    return task_id


def _insert_recoverable_execution(database: DatabaseRuntime):
    task_id = uuid4()
    attempt_id = uuid4()
    now = datetime.now(timezone.utc)
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": str(uuid4()),
        "native_process_id": "integration-test-process",
        "native_manifest_path": "C:/frankenstein-integration/manifest.json",
        "native_session_id": f"integration-{uuid4()}",
    }
    request = {
        "request": "existing execution recovery integration test",
        "intended_outcome": "",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": None,
        "checkout_id": None,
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
                ) VALUES (%s, 'executing', %s::jsonb, '{{}}'::jsonb, 1, 1, %s, %s, %s)
                """,
                (str(task_id), json.dumps(request), str(attempt_id), now, now),
            )
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_execution_attempts (
                    id, task_id, attempt_number, status, role_id, harness_id,
                    model_id, metadata, started_at, created_at
                ) VALUES (%s, %s, 1, 'running', 'integration', 'codex',
                          'integration-model', %s::jsonb, %s, %s)
                """,
                (str(attempt_id), str(task_id), json.dumps(metadata), now, now),
            )
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_worker_leases (
                    task_id, worker_id, lease_token, leased_at, heartbeat_at, expires_at
                ) VALUES (
                    %s, 'expired-integration-worker', %s, %s, %s,
                    clock_timestamp() - INTERVAL '1 second'
                )
                """,
                (str(task_id), str(uuid4()), now, now),
            )
    return task_id, attempt_id, metadata


def _read_lease(database: DatabaseRuntime, task_id):
    with database.connect(purpose="worker.recovery") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT worker_id, lease_token, expires_at > clock_timestamp()
                FROM "{database.settings.schema}".frank_worker_leases
                WHERE task_id = %s
                """,
                (str(task_id),),
            )
            return cursor.fetchone()


def test_concurrent_claims_grant_exactly_one_worker_ownership(live_database):
    task_id = _insert_task(live_database, status="ready")
    coordinator = WorkerCoordinator(live_database)

    def claim(worker_id):
        return coordinator.claim_ready_task(worker_id, lease_seconds=30)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(claim, "live-worker-a"),
            pool.submit(claim, "live-worker-b"),
        ]
        leases = [future.result(timeout=20) for future in futures]

    winners = [lease for lease in leases if lease is not None]
    assert len(winners) == 1
    assert winners[0].task_id == task_id
    assert _read_lease(live_database, task_id)[0] == winners[0].worker_id


def test_expired_execution_lease_is_retained_then_reclaimed_without_redispatch(
    live_database,
):
    task_id, attempt_id, _ = _insert_recoverable_execution(live_database)
    coordinator = WorkerCoordinator(live_database)

    # Expiry detection must not infer that the native process has stopped.
    cleaned = coordinator.recover_expired_leases()
    assert task_id not in cleaned

    old_lease = _read_lease(live_database, task_id)
    assert old_lease is not None
    assert old_lease[0] == "expired-integration-worker"
    assert old_lease[2] is False

    with live_database.connect(purpose="worker.recovery") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT event_type, payload
                FROM "{live_database.settings.schema}".frank_task_events
                WHERE task_id = %s
                ORDER BY sequence
                """,
                (str(task_id),),
            )
            events = cursor.fetchall()

    deferred = [payload for event_type, payload in events
                if event_type == "worker.lease_expiry_recovery_deferred"]
    assert len(deferred) == 1
    assert deferred[0]["lease_retained"] is True
    assert deferred[0]["new_dispatch"] is False
    assert deferred[0]["classification"] == "existing_codex_execution"

    recovered = coordinator.claim_recoverable_task(
        "live-recovery-worker",
        lease_seconds=30,
        task_id=task_id,
    )
    assert recovered is not None
    assert recovered.task_id == task_id
    assert recovered.worker_id == "live-recovery-worker"
    assert recovered.expires_at > datetime.now(timezone.utc)

    current_lease = _read_lease(live_database, task_id)
    assert current_lease is not None
    assert current_lease[0] == "live-recovery-worker"
    assert current_lease[2] is True

    with live_database.connect(purpose="worker.recovery") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT event_type, payload
                FROM "{live_database.settings.schema}".frank_task_events
                WHERE task_id = %s
                ORDER BY sequence DESC
                LIMIT 1
                """,
                (str(task_id),),
            )
            event_type, payload = cursor.fetchone()

    assert event_type == "worker.execution_reclaimed"
    assert payload["attempt_id"] == str(attempt_id)
    assert payload["existing_execution"] is True
    assert payload["new_dispatch"] is False
    assert payload["reclaimed_expired_lease"] is True


class _ExistingExecutionOnly:
    def recovery_capabilities(self, harness_id: str):
        if harness_id != "codex":
            return frozenset()
        return frozenset({
            ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT,
        })

    def __init__(self):
        self.start_calls = []
        self.poll_calls = []

    def start(self, *args, **kwargs):
        self.start_calls.append((args, kwargs))
        raise AssertionError("Recovery must not start a new native execution.")

    def poll(self, task_id, attempt_id, *, actor):
        self.poll_calls.append((task_id, attempt_id, actor))
        return SimpleNamespace(status="running")

    def cancel(self, *args, **kwargs):
        raise AssertionError("This recovery test must not cancel the execution.")


def test_shutdown_blocks_dispatch_but_allows_existing_execution_reattachment(
    live_database,
):
    task_id, attempt_id, _ = _insert_recoverable_execution(live_database)
    coordinator = WorkerCoordinator(live_database)
    repository = PostgresTaskRepository(live_database)
    executions = _ExistingExecutionOnly()

    # HarnessWorker's orchestration port is intentionally separate from
    # WorkerCoordinator, which owns database leases and recovery claims.
    orchestration = SimpleNamespace(
        claim_next_task=lambda *args, **kwargs: None,
        claim_recoverable_task=coordinator.claim_recoverable_task,
        heartbeat=coordinator.heartbeat,
    )
    worker = HarnessWorker(
        orchestration=orchestration,
        repository=repository,
        worker_coordinator=coordinator,
        execution_coordinator=executions,
        request_factory=lambda *_: pytest.fail(
            "Recovery must not prepare a new dispatch request."
        ),
        worker_id="shutdown-recovery-worker",
        lease_seconds=30,
    )

    snapshot = worker.request_shutdown()
    assert snapshot["accepting_work"] is False
    assert worker.claim_and_dispatch() is None

    session = worker.recover_next_execution()
    assert session is not None
    assert session.task_id == str(task_id)
    assert session.attempt_id == str(attempt_id)
    assert session.execution.native_session_id.startswith("integration-")
    assert executions.start_calls == []
    assert executions.poll_calls == [
        (str(task_id), str(attempt_id), "recovery:shutdown-recovery-worker")
    ]

def test_m2810_concurrent_recovery_claims_grant_exactly_one_owner(
    live_database,
):
    task_id, _, _ = _insert_recoverable_execution(live_database)
    coordinator = WorkerCoordinator(live_database)

    def claim(worker_id):
        return coordinator.claim_recoverable_task(
            worker_id,
            lease_seconds=30,
            task_id=task_id,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(claim, "recovery-racer-a"),
            pool.submit(claim, "recovery-racer-b"),
        ]
        results = [future.result(timeout=20) for future in futures]

    winners = [result for result in results if result is not None]
    assert len(winners) == 1
    assert winners[0].task_id == task_id

    current_lease = _read_lease(live_database, task_id)
    assert current_lease is not None
    assert current_lease[0] == winners[0].worker_id
    assert current_lease[2] is True


def test_m2810_expiry_scan_racing_recovery_claim_preserves_lease(
    live_database,
):
    task_id, _, _ = _insert_recoverable_execution(live_database)
    coordinator = WorkerCoordinator(live_database)

    def scan():
        return coordinator.recover_expired_leases(limit=10)

    def claim():
        return coordinator.claim_recoverable_task(
            "expiry-race-recovery-worker",
            lease_seconds=30,
            task_id=task_id,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        scan_future = pool.submit(scan)
        claim_future = pool.submit(claim)

        # Both operations must finish without deadlock. The scanner may
        # either observe the expired lease first or find it already renewed.
        cleaned = scan_future.result(timeout=20)
        recovered = claim_future.result(timeout=20)

    # SKIP LOCKED may make the first claim return None while the
    # expiry scanner owns the task row. Retry after its transaction commits.
    if recovered is None:
        recovered = claim()

    assert task_id not in cleaned
    assert recovered is not None
    assert recovered.task_id == task_id
    assert recovered.worker_id == "expiry-race-recovery-worker"

    current_lease = _read_lease(live_database, task_id)
    assert current_lease is not None
    assert current_lease[0] == "expiry-race-recovery-worker"
    assert current_lease[2] is True

    with live_database.connect(purpose="worker.recovery") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT COUNT(*)
                FROM "{live_database.settings.schema}".frank_task_events
                WHERE task_id = %s
                  AND event_type = 'worker.lease_expiry_recovery_deferred'
                """,
                (str(task_id),),
            )
            deferred_count = cursor.fetchone()[0]

    # Depending on which transaction acquired the task lock first,
    # expiry detection may or may not have recorded its deferred event.
    assert deferred_count in (0, 1)
