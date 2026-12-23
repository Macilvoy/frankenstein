r"""Opt-in live PostgreSQL tests for worker leases, recovery, and authorized dispatch.

Run against the configured local credential-backed database with:

    $env:FRANKENSTEIN_POSTGRES_INTEGRATION = "1"
    .\.venv\Scripts\python.exe -m pytest -q tests\test_live_postgres_worker_integration.py

Every test uses a fresh, randomly named schema and drops only that schema.
The configured application schema and its data are never modified.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import traceback
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest

from core.orchestrator.bootstrap import create_local_database_runtime
from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.migrations import apply_migrations
from core.application import create_application
from core.orchestrator.models import AttemptStatus, TaskStatus
from core.orchestrator.repositories import PostgresTaskRepository
from core.orchestrator.workers import WorkerCoordinator
from core.policies.task_authorization import JsonTaskAuthorizationPolicy
from integrations.contracts import (
    ExecutionRecoveryCapability,
    HarnessExecution,
    HarnessExecutionRequest,
    HarnessExecutionResult,
)
from integrations.execution import HarnessExecutionCoordinator
from integrations.registry import (
    HarnessRegistry,
    HarnessSpec,
    build_default_harness_registry,
)
from integrations.worker import HarnessWorker
from integrations.worker_service import WorkerService
from integrations.windows_supervisor_output_store import PostgresSupervisorOutputStore
from integrations.windows_supervisor_reconciliation import (
    PostgresSupervisorReconciliationStore,
    SupervisorReconciliationError,
)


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
    except BaseException:
        # Cleanup is best-effort when setup fails. Never replace the original
        # connection or migration exception with a secondary cleanup failure.
        try:
            with database.connect(purpose="orchestration.migrations") as connection:
                with connection.cursor() as cursor:
                    cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        except Exception:
            pass
        raise

    try:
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
    if status != "ready":
        raise ValueError("The live claim fixture only supports ready tasks.")
    task_id, _ = _insert_ready_task_with_attempt(
        database,
        authorization_requirements=(),
    )
    return UUID(str(task_id))


def _insert_recoverable_execution(
    database: DatabaseRuntime,
    *,
    harness_id: str = "codex",
    detached_supervisor: bool = False,
):
    task_id = uuid4()
    attempt_id = uuid4()
    now = datetime.now(timezone.utc)
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": str(uuid4()),
    }
    if detached_supervisor:
        metadata.update({
            "native_dispatch_mode": "detached_windows_supervisor",
            "supervisor_root_id": "integration-trusted-root",
            "supervisor_endpoint_id": uuid4().hex,
            "supervisor_pid": "12345",
        })
        if harness_id == "omp":
            metadata["native_session_id"] = str(uuid4())
    else:
        metadata.update({
            "native_process_id": "integration-test-process",
            "native_manifest_path": "C:/frankenstein-integration/manifest.json",
            "native_session_id": f"integration-{uuid4()}",
        })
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
                ) VALUES (%s, %s, 1, 'running', 'integration', %s,
                          'integration-model', %s::jsonb, %s, %s)
                """,
                (str(attempt_id), str(task_id), harness_id, json.dumps(metadata), now, now),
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


@pytest.mark.parametrize("harness_id", ["hermes", "omp"])
def test_expired_detached_supervisor_execution_is_discoverable_and_reclaimable(
    live_database, harness_id,
):
    task_id, attempt_id, metadata = _insert_recoverable_execution(
        live_database, harness_id=harness_id, detached_supervisor=True,
    )
    coordinator = WorkerCoordinator(live_database)

    candidate = coordinator.peek_recoverable_task(task_id=task_id)
    if candidate is None:
        schema = live_database.settings.schema
        with live_database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT t.status, a.status, a.harness_id, a.metadata,
                           (a.status = 'running' AND t.status IN ('waiting', 'executing')
                            AND COALESCE(a.metadata->>'recovery_blocked', 'false') <> 'true') AS active_status_valid,
                           a.metadata->>'dispatch_state' = 'started' AS dispatch_started,
                           NULLIF(a.metadata->>'harness_execution_id', '') IS NOT NULL AS execution_id_valid,
                           a.metadata->>'native_dispatch_mode' = 'detached_windows_supervisor' AS dispatch_mode_valid,
                           NULLIF(a.metadata->>'supervisor_root_id', '') IS NOT NULL AS root_valid,
                           a.metadata->>'supervisor_endpoint_id' ~ '^[0-9a-f]{{32}}$' AS endpoint_valid,
                           a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{{0,9}}$' AS pid_valid,
                           (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL) AS session_valid,
                           EXISTS (SELECT 1 FROM "{schema}".frank_worker_leases l
                                   WHERE l.task_id=t.id AND l.expires_at>clock_timestamp()) AS live_lease,
                           EXISTS (SELECT 1 FROM "{schema}".frank_task_controls c
                                   WHERE c.task_id=t.id) AS has_control,
                           t.id::text = %s AS target_matches
                    FROM "{schema}".frank_tasks t
                    JOIN "{schema}".frank_execution_attempts a
                      ON a.id=t.current_attempt_id AND a.task_id=t.id
                    WHERE t.id=%s
                    """,
                    (str(task_id), str(task_id)),
                )
                diagnostic = cursor.fetchone()
        assert candidate is not None, f"Detached recovery candidate rejected; row diagnostics: {diagnostic!r}"
    assert str(candidate.id) == str(task_id)
    cleaned = coordinator.recover_expired_leases()
    assert task_id not in cleaned

    with live_database.connect(purpose="worker.recovery") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT payload
                FROM "{live_database.settings.schema}".frank_task_events
                WHERE task_id = %s
                  AND event_type = 'worker.lease_expiry_recovery_deferred'
                """,
                (str(task_id),),
            )
            payload = cursor.fetchone()[0]
    assert payload["classification"] == "existing_detached_supervisor_execution"
    assert payload["recovery_action"] == "claim_existing_execution"
    assert payload["new_dispatch"] is False

    lease = coordinator.claim_recoverable_task(
        "detached-recovery-worker", lease_seconds=30, task_id=task_id,
    )
    assert lease is not None
    assert lease.task_id == task_id
    assert lease.worker_id == "detached-recovery-worker"
    assert str(metadata["harness_execution_id"])


def test_process_local_hermes_execution_is_not_eligible_for_detached_recovery(
    live_database,
):
    task_id, _, _ = _insert_recoverable_execution(
        live_database, harness_id="hermes", detached_supervisor=False,
    )
    coordinator = WorkerCoordinator(live_database)

    assert coordinator.peek_recoverable_task() is None
    assert coordinator.claim_recoverable_task(
        "detached-recovery-worker", lease_seconds=30, task_id=task_id,
    ) is None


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


def _insert_ready_task_with_attempt(
    database: DatabaseRuntime,
    *,
    authorization_requirements: tuple[str, ...],
    harness_id: str = "codex",
    model_id: str = "integration-model",
):
    task_id = uuid4()
    attempt_id = uuid4()
    now = datetime.now(timezone.utc)
    request = {
        "request": "live PostgreSQL authorized worker dispatch integration test",
        "intended_outcome": "verify durable authorization before adapter handoff",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": None,
        "checkout_id": None,
        "user_constraints": [],
        "authorization_requirements": list(authorization_requirements),
    }
    with database.connect(purpose="task.create") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_tasks (
                    id, status, request, state, version, attempt_count,
                    current_attempt_id, created_at, updated_at
                ) VALUES (%s, 'ready', %s::jsonb, '{{}}'::jsonb, 0, 1, %s, %s, %s)
                """,
                (str(task_id), json.dumps(request), str(attempt_id), now, now),
            )
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_execution_attempts (
                    id, task_id, attempt_number, status, role_id, harness_id,
                    model_id, metadata, created_at
                ) VALUES (%s, %s, 1, 'queued', 'integration', %s,
                          %s, '{{}}'::jsonb, %s)
                """,
                (str(attempt_id), str(task_id), harness_id, model_id, now),
            )
    return str(task_id), str(attempt_id)


class _LiveDispatchAdapter:
    identifier = "codex"

    def __init__(self):
        self.started = []

    def inspect(self):
        raise AssertionError("Live dispatch test does not perform discovery.")

    def start(self, request):
        execution_id = f"live-pg-{uuid4()}"
        self.started.append(request)
        return HarnessExecution(
            execution_id=execution_id,
            harness_id=self.identifier,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
        )

    def get_result(self, execution_id):
        return HarnessExecutionResult(
            execution_id=execution_id,
            status="running",
            output="",
        )

    def cancel(self, execution_id):
        return None


def _live_worker_runtime(database, adapter, policy, tmp_path):
    application = create_application(
        database_runtime=database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    registry = HarnessRegistry(
        specs=(HarnessSpec("codex", "Codex"),),
        adapters=(adapter,),
    )
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    def request_factory(task, attempt, context_result, events=()):
        return HarnessExecutionRequest(
            task_id=str(task.id),
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt="Perform only the deterministic live PostgreSQL integration action.",
            model_id=attempt.model_id,
            metadata={
                "harness_id": "codex",
                "cwd": str(tmp_path),
            },
        )

    worker = application.create_harness_worker(
        request_factory=request_factory,
        worker_id="live-postgres-integration-worker",
        lease_seconds=30,
    )
    return application, WorkerService(worker, max_active_executions=1)


def test_worker_service_dispatches_authorized_attempt_through_live_postgres(
    live_database, tmp_path,
):
    task_id, attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("project.read", "code.modify"),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        assert service.start()["ready"] is True
        result = service.run_once()

        assert result["dispatched"] == 1
        assert result["active_execution_count"] == 1
        assert len(adapter.started) == 1
        assert adapter.started[0].task_id == task_id
        assert adapter.started[0].attempt_id == attempt_id

        repository = application.task_repository
        task = repository.get_task(task_id)
        assert task.status == TaskStatus.EXECUTING
        attempt = next(
            item for item in repository.get_attempts(task_id)
            if str(item.id) == attempt_id
        )
        assert attempt.status == AttemptStatus.RUNNING
        assert attempt.metadata["dispatch_state"] == "started"
        assert attempt.metadata["harness_execution_id"].startswith("live-pg-")

        lease = _read_lease(live_database, task_id)
        assert lease is not None
        assert lease[0] == "live-postgres-integration-worker"
        assert lease[2] is True

        events = repository.list_events(task_id)
        claim = next(
            event for event in events
            if event.event_type == "worker.task_claimed"
        )
        assert claim.payload["authorization_outcome"] == "satisfied"
        assert claim.payload["policy_reference"] == (
            "live-postgres-integration-policy"
        )
    finally:
        application.close()


def test_live_postgres_dispatch_waits_for_durable_authorization_approval(
    live_database, tmp_path,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("external.publish",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        pending = service.run_once()
        assert pending["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None

        repository = application.task_repository
        task = repository.get_task(task_id)
        assert task.status == TaskStatus.WAITING_FOR_APPROVAL
        request_event = next(
            event for event in repository.list_events(task_id)
            if event.event_type == "authorization.approval_requested"
        )
        approved = application.orchestration.approve_task(
            task_id,
            expected_version=task.version,
            approver_id="live-integration-reviewer",
            requirements_covered=("external.publish",),
            policy_reference=request_event.payload["policy_reference"],
            policy_context_fingerprint=request_event.payload[
                "policy_context_fingerprint"
            ],
            reason="Approved for live PostgreSQL integration verification.",
        )
        assert approved.status == TaskStatus.READY
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None

        dispatched = service.run_once()
        assert dispatched["dispatched"] == 1
        assert len(adapter.started) == 1
        assert repository.get_task(task_id).status == TaskStatus.EXECUTING
        lease = _read_lease(live_database, task_id)
        assert lease is not None
        assert lease[0] == "live-postgres-integration-worker"
        assert lease[2] is True
    finally:
        application.close()


def test_live_postgres_denied_policy_never_claims_or_dispatches(
    live_database, tmp_path,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("production.deploy",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        result = service.run_once()

        assert result["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None
        assert application.task_repository.get_task(task_id).status == (
            TaskStatus.FAILED
        )
        events = application.task_repository.list_events(task_id)
        assert any(
            event.event_type == "authorization.denied"
            for event in events
        ) or any(
            event.event_type == "authorization.failed"
            for event in events
        )
    finally:
        application.close()


@pytest.mark.parametrize("invalidation", ("revocation", "policy_change"))
def test_live_postgres_approval_is_invalidated_before_adapter_handoff(
    live_database, tmp_path, invalidation,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("external.publish",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        pending = service.run_once()
        assert pending["dispatched"] == 0
        assert adapter.started == []
        task = application.task_repository.get_task(task_id)
        assert task.status == TaskStatus.WAITING_FOR_APPROVAL
        request_event = next(
            event for event in application.task_repository.list_events(task_id)
            if event.event_type == "authorization.approval_requested"
        )
        approved = application.orchestration.approve_task(
            task_id,
            expected_version=task.version,
            approver_id="live-integration-reviewer",
            requirements_covered=("external.publish",),
            policy_reference=request_event.payload["policy_reference"],
            policy_context_fingerprint=request_event.payload[
                "policy_context_fingerprint"
            ],
            reason="Approve only for invalidation integration verification.",
        )
        assert approved.status == TaskStatus.READY

        if invalidation == "revocation":
            application.orchestration.revoke_authorization(
                task_id,
                expected_version=approved.version,
                actor="live-integration-operator",
                reason="Verify revocation blocks a previously approved dispatch.",
                policy_reference="live-postgres-integration-policy",
            )
        else:
            # Changing the deployment policy changes its fingerprint. The
            # previous approval must not authorize dispatch under new policy.
            policy.policy_id = "live-postgres-integration-policy-v2"

        result = service.run_once()

        assert result["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None
        assert application.task_repository.get_task(task_id).status == (
            TaskStatus.WAITING_FOR_APPROVAL
        )
        events = application.task_repository.list_events(task_id)
        if invalidation == "revocation":
            assert any(
                event.event_type == "authorization.revoked"
                for event in events
            )
        assert sum(
            event.event_type == "authorization.approval_requested"
            for event in events
        ) >= 2
    finally:
        application.close()

def test_worker_service_executes_real_harness_and_persists_result(
    live_database, tmp_path,
):
    """Opt-in end-to-end PostgreSQL -> worker -> native harness verification."""
    if os.environ.get("FRANKENSTEIN_REAL_HARNESS_INTEGRATION") != "1":
        pytest.skip(
            "Set FRANKENSTEIN_REAL_HARNESS_INTEGRATION=1 to launch a real native harness."
        )

    harness_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS", "hermes").strip().lower()
    if harness_id not in {"hermes", "omp"}:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS must be 'hermes' or 'omp'.")
    default_timeout = 420 if harness_id == "hermes" else 660
    try:
        timeout_seconds = int(os.environ.get(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS",
            str(default_timeout),
        ))
    except ValueError:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be an integer.")
    if not 1 <= timeout_seconds <= 1800:
        pytest.fail(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be between 1 and 1800."
        )

    registry = build_default_harness_registry()
    adapter = registry.get_adapter(harness_id)
    assert adapter is not None
    inspection = adapter.inspect()
    assert inspection.availability.value == "available", (
        f"{harness_id} is not available: {inspection.descriptor.diagnostic}"
    )
    # Keep native process logs inside this disposable integration directory.
    adapter.data_dir = tmp_path / "harness-executions"

    marker = f"FRANKENSTEIN_WORKER_E2E_{uuid4().hex.upper()}"
    # Trusted dispatch intentionally fails closed for tasks with no
    # explicit authorization requirements. Give this integration task one
    # deployment-approved capability so it exercises the real authorized path.
    task_id, attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-native-harness-integration-policy",
        worker_id="live-native-harness-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("integration.execute",),
        approval_required=(),
        denied=(),
    )
    application = create_application(
        database_runtime=live_database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    # Replace the default registry with the inspected adapter instance so its
    # execution output is isolated under this test's temporary directory.
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    def request_factory(task, attempt, context_result, events=()):
        return HarnessExecutionRequest(
            task_id=str(task.id),
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt=(
                "Do not use tools, modify files, or execute commands. "
                f"Reply with exactly this marker and nothing else: {marker}"
            ),
            model_id=None,
            metadata={"harness_id": harness_id, "cwd": str(tmp_path)},
        )

    service = None
    try:
        worker = application.create_harness_worker(
            request_factory=request_factory,
            worker_id="live-native-harness-integration-worker",
            lease_seconds=30,
        )
        service = WorkerService(
            worker,
            poll_interval_seconds=0.5,
            max_active_executions=1,
        )
        assert service.start()["ready"] is True
        dispatched = service.run_once()
        assert dispatched["dispatched"] == 1
        assert dispatched["active_execution_count"] == 1

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            service.run_once()
            attempt = next(
                item for item in application.task_repository.get_attempts(task_id)
                if str(item.id) == attempt_id
            )
            if attempt.status in {
                AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
                AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
            }:
                break
            time.sleep(0.5)
        else:
            # Stop the actual native process before failing; never leave a
            # timed-out harness running after the integration schema is dropped.
            application.harness_execution_coordinator.cancel(task_id, attempt_id)
            cleanup_deadline = time.monotonic() + 20
            while time.monotonic() < cleanup_deadline:
                service.run_once()
                current = next(
                    item for item in application.task_repository.get_attempts(task_id)
                    if str(item.id) == attempt_id
                )
                if current.status in {
                    AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
                    AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
                }:
                    break
                time.sleep(0.5)
            pytest.fail(
                f"{harness_id} did not finish within {timeout_seconds} seconds; native cancellation was requested."
            )

        repository = application.task_repository
        task = repository.get_task(task_id)
        attempt = next(
            item for item in repository.get_attempts(task_id)
            if str(item.id) == attempt_id
        )
        persisted = repository.get_execution_result(task_id, attempt_id)
        assert task.status == TaskStatus.COMPLETED
        assert attempt.status == AttemptStatus.SUCCEEDED
        assert attempt.harness_id == harness_id
        assert attempt.metadata["dispatch_state"] == "started"
        assert persisted is not None
        assert persisted.status == AttemptStatus.SUCCEEDED
        assert marker in persisted.output
        assert service.snapshot()["active_execution_count"] == 0
    finally:
        if service is not None:
            try:
                service.request_shutdown()
                if service.snapshot()["active_execution_count"]:
                    service.run_once()
            except Exception:
                pass
        application.close()

def test_worker_reuses_real_harness_session_across_sequential_tasks(
    live_database, tmp_path,
):
    """Opt-in real two-turn session continuity through PostgreSQL and WorkerService."""
    if os.environ.get("FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION") != "1":
        pytest.skip(
            "Set FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION=1 "
            "to run the two-task native session integration."
        )

    harness_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS", "hermes").strip().lower()
    if harness_id not in {"hermes", "omp"}:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS must be 'hermes' or 'omp'.")
    model_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS_MODEL", "Qwen4").strip()
    if not model_id:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_MODEL must not be empty.")
    default_timeout = 420 if harness_id == "hermes" else 660
    try:
        timeout_seconds = int(os.environ.get(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS",
            str(default_timeout),
        ))
    except ValueError:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be an integer.")
    if not 1 <= timeout_seconds <= 1800:
        pytest.fail(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be between 1 and 1800."
        )

    registry = build_default_harness_registry()
    adapter = registry.get_adapter(harness_id)
    assert adapter is not None
    inspection = adapter.inspect()
    assert inspection.availability.value == "available", (
        f"{harness_id} is not available: {inspection.descriptor.diagnostic}"
    )
    adapter.data_dir = tmp_path / "harness-session-executions"

    token = f"FRANKENSTEIN_PRIVATE_SESSION_TOKEN_{uuid4().hex.upper()}"
    first_task_id, first_attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
        model_id=model_id,
    )
    second_task_id, second_attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
        model_id=model_id,
    )

    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-native-session-integration-policy",
        worker_id="live-native-session-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("integration.execute",),
        approval_required=(),
        denied=(),
    )
    application = create_application(
        database_runtime=live_database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    prompts = {
        first_task_id: (
            "Do not use tools, modify files, or execute commands. "
            "Remember this exact private token for the next message in this "
            f"same conversation: {token}. Reply only 'Remembered'."
        ),
        second_task_id: (
            "Do not use tools, modify files, or execute commands. "
            "What exact private token did I ask you to remember in the "
            "previous turn of this same conversation? Reply with only the token."
        ),
    }
    affinity_key = f"live-session-continuity-{uuid4()}"
    started_requests = []
    original_start = adapter.start

    def capture_start(request):
        started_requests.append(request)
        return original_start(request)

    adapter.start = capture_start

    def request_factory(task, attempt, context_result, events=()):
        task_id = str(task.id)
        if task_id not in prompts:
            raise AssertionError(f"Unexpected task dispatched: {task_id}")
        return HarnessExecutionRequest(
            task_id=task_id,
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt=prompts[task_id],
            model_id=model_id,
            metadata={
                "harness_id": harness_id,
                "model": model_id,
                "cwd": str(tmp_path),
                "native_session_affinity_key": affinity_key,
            },
        )

    service = None
    try:
        worker = application.create_harness_worker(
            request_factory=request_factory,
            worker_id="live-native-session-integration-worker",
            lease_seconds=30,
        )
        service = WorkerService(
            worker,
            poll_interval_seconds=0.5,
            max_active_executions=1,
        )
        assert service.start()["ready"] is True
        first_dispatch = service.run_once()
        assert first_dispatch["dispatched"] == 1
        assert first_dispatch["active_execution_count"] == 1

        deadline = time.monotonic() + (timeout_seconds * 2) + 60
        terminal = {
            AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
            AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
        }
        while time.monotonic() < deadline:
            service.run_once()
            first_attempt = next(
                item for item in application.task_repository.get_attempts(first_task_id)
                if str(item.id) == first_attempt_id
            )
            second_attempt = next(
                item for item in application.task_repository.get_attempts(second_task_id)
                if str(item.id) == second_attempt_id
            )
            if first_attempt.status in terminal and second_attempt.status in terminal:
                break
            time.sleep(0.5)
        else:
            for task_id, attempt_id in (
                (first_task_id, first_attempt_id),
                (second_task_id, second_attempt_id),
            ):
                current = next(
                    item for item in application.task_repository.get_attempts(task_id)
                    if str(item.id) == attempt_id
                )
                if current.status not in terminal:
                    application.harness_execution_coordinator.cancel(task_id, attempt_id)
            cleanup_deadline = time.monotonic() + 30
            while time.monotonic() < cleanup_deadline:
                service.run_once()
                statuses = [
                    next(
                        item for item in application.task_repository.get_attempts(task_id)
                        if str(item.id) == attempt_id
                    ).status
                    for task_id, attempt_id in (
                        (first_task_id, first_attempt_id),
                        (second_task_id, second_attempt_id),
                    )
                ]
                if all(status in terminal for status in statuses):
                    break
                time.sleep(0.5)
            pytest.fail(
                f"{harness_id} did not complete both session turns within "
                f"{(timeout_seconds * 2) + 60} seconds; native cancellation was requested."
            )

        repository = application.task_repository
        first_attempt = next(
            item for item in repository.get_attempts(first_task_id)
            if str(item.id) == first_attempt_id
        )
        second_attempt = next(
            item for item in repository.get_attempts(second_task_id)
            if str(item.id) == second_attempt_id
        )
        first_result = repository.get_execution_result(first_task_id, first_attempt_id)
        second_result = repository.get_execution_result(second_task_id, second_attempt_id)

        assert repository.get_task(first_task_id).status == TaskStatus.COMPLETED
        assert repository.get_task(second_task_id).status == TaskStatus.COMPLETED
        assert first_attempt.status == AttemptStatus.SUCCEEDED
        assert second_attempt.status == AttemptStatus.SUCCEEDED
        assert first_result is not None and first_result.status == AttemptStatus.SUCCEEDED
        assert second_result is not None and second_result.status == AttemptStatus.SUCCEEDED
        assert len(started_requests) == 2
        assert [request.task_id for request in started_requests] == [
            first_task_id, second_task_id,
        ]

        first_session_id = first_attempt.metadata.get("native_session_id")
        second_session_id = second_attempt.metadata.get("native_session_id")
        assert isinstance(first_session_id, str) and first_session_id
        assert second_session_id == first_session_id
        assert started_requests[1].metadata.get("native_session_id") == first_session_id
        assert token in second_result.output
        assert service.snapshot()["active_execution_count"] == 0
    finally:
        if service is not None:
            try:
                service.request_shutdown()
                if service.snapshot()["active_execution_count"]:
                    service.run_once()
            except Exception:
                pass
        application.close()



def test_supervisor_terminal_ack_is_idempotent_and_rejects_conflicts(live_database):
    task_id = uuid4()
    attempt_id = uuid4()
    execution_id = f"supervisor-{uuid4().hex}"
    now = datetime.now(timezone.utc)
    metadata = {"harness_execution_id": execution_id}
    request = {
        "request": "supervisor terminal acknowledgement integration test",
        "intended_outcome": "",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": None,
        "checkout_id": None,
        "user_constraints": [],
        "authorization_requirements": [],
    }

    with live_database.connect(purpose="task.create") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO "{live_database.settings.schema}".frank_tasks (
                    id, status, request, state, version, attempt_count,
                    current_attempt_id, created_at, updated_at
                ) VALUES (%s, 'completed', %s::jsonb, '{{}}'::jsonb, 2, 1, %s, %s, %s)
                """,
                (str(task_id), json.dumps(request), str(attempt_id), now, now),
            )
            cursor.execute(
                f"""
                INSERT INTO "{live_database.settings.schema}".frank_execution_attempts (
                    id, task_id, attempt_number, status, role_id, harness_id,
                    model_id, metadata, started_at, finished_at, created_at
                ) VALUES (%s, %s, 1, 'succeeded', 'integration', 'hermes',
                          'integration-model', %s::jsonb, %s, %s, %s)
                """,
                (
                    str(attempt_id), str(task_id), json.dumps(metadata),
                    now, now, now,
                ),
            )

    store = PostgresSupervisorReconciliationStore(live_database)
    values = {
        "execution_id": execution_id,
        "task_id": str(task_id),
        "attempt_id": str(attempt_id),
        "journal_sequence": 3,
        "journal_sha256": "a" * 64,
        "capture_sequence": 7,
    }
    assert store.persist_terminal_ack(**values) is True
    assert store.persist_terminal_ack(**values) is True

    with pytest.raises(SupervisorReconciliationError, match="Conflicting durable acknowledgement"):
        store.persist_terminal_ack(**{**values, "journal_sha256": "b" * 64})

    with live_database.connect(purpose="supervisor.terminal_ack") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT count(*)
                FROM "{live_database.settings.schema}".frank_supervisor_reconciliations
                WHERE execution_id = %s
                """,
                (execution_id,),
            )
            assert cursor.fetchone()[0] == 1
    cleaned = coordinator.recover_expired_leases()
    assert task_id not in cleaned

    with live_database.connect(purpose="worker.recovery") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT payload
                FROM "{live_database.settings.schema}".frank_task_events
                WHERE task_id = %s
                  AND event_type = 'worker.lease_expiry_recovery_deferred'
                """,
                (str(task_id),),
            )
            payload = cursor.fetchone()[0]
    assert payload["classification"] == "existing_detached_supervisor_execution"
    assert payload["recovery_action"] == "claim_existing_execution"
    assert payload["new_dispatch"] is False

    lease = coordinator.claim_recoverable_task(
        "detached-recovery-worker", lease_seconds=30, task_id=task_id,
    )
    assert lease is not None
    assert lease.task_id == task_id
    assert lease.worker_id == "detached-recovery-worker"
    assert str(metadata["harness_execution_id"])


def test_process_local_hermes_execution_is_not_eligible_for_detached_recovery(
    live_database,
):
    task_id, _, _ = _insert_recoverable_execution(
        live_database, harness_id="hermes", detached_supervisor=False,
    )
    coordinator = WorkerCoordinator(live_database)

    assert coordinator.peek_recoverable_task() is None
    assert coordinator.claim_recoverable_task(
        "detached-recovery-worker", lease_seconds=30, task_id=task_id,
    ) is None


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


def _insert_ready_task_with_attempt(
    database: DatabaseRuntime,
    *,
    authorization_requirements: tuple[str, ...],
    harness_id: str = "codex",
    model_id: str = "integration-model",
):
    task_id = uuid4()
    attempt_id = uuid4()
    now = datetime.now(timezone.utc)
    request = {
        "request": "live PostgreSQL authorized worker dispatch integration test",
        "intended_outcome": "verify durable authorization before adapter handoff",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": None,
        "checkout_id": None,
        "user_constraints": [],
        "authorization_requirements": list(authorization_requirements),
    }
    with database.connect(purpose="task.create") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_tasks (
                    id, status, request, state, version, attempt_count,
                    current_attempt_id, created_at, updated_at
                ) VALUES (%s, 'ready', %s::jsonb, '{{}}'::jsonb, 0, 1, %s, %s, %s)
                """,
                (str(task_id), json.dumps(request), str(attempt_id), now, now),
            )
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_execution_attempts (
                    id, task_id, attempt_number, status, role_id, harness_id,
                    model_id, metadata, created_at
                ) VALUES (%s, %s, 1, 'queued', 'integration', %s,
                          %s, '{{}}'::jsonb, %s)
                """,
                (str(attempt_id), str(task_id), harness_id, model_id, now),
            )
    return str(task_id), str(attempt_id)


class _LiveDispatchAdapter:
    identifier = "codex"

    def __init__(self):
        self.started = []

    def inspect(self):
        raise AssertionError("Live dispatch test does not perform discovery.")

    def start(self, request):
        execution_id = f"live-pg-{uuid4()}"
        self.started.append(request)
        return HarnessExecution(
            execution_id=execution_id,
            harness_id=self.identifier,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
        )

    def get_result(self, execution_id):
        return HarnessExecutionResult(
            execution_id=execution_id,
            status="running",
            output="",
        )

    def cancel(self, execution_id):
        return None


def _live_worker_runtime(database, adapter, policy, tmp_path):
    application = create_application(
        database_runtime=database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    registry = HarnessRegistry(
        specs=(HarnessSpec("codex", "Codex"),),
        adapters=(adapter,),
    )
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    def request_factory(task, attempt, context_result, events=()):
        return HarnessExecutionRequest(
            task_id=str(task.id),
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt="Perform only the deterministic live PostgreSQL integration action.",
            model_id=attempt.model_id,
            metadata={
                "harness_id": "codex",
                "cwd": str(tmp_path),
            },
        )

    worker = application.create_harness_worker(
        request_factory=request_factory,
        worker_id="live-postgres-integration-worker",
        lease_seconds=30,
    )
    return application, WorkerService(worker, max_active_executions=1)


def test_worker_service_dispatches_authorized_attempt_through_live_postgres(
    live_database, tmp_path,
):
    task_id, attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("project.read", "code.modify"),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        assert service.start()["ready"] is True
        result = service.run_once()

        assert result["dispatched"] == 1
        assert result["active_execution_count"] == 1
        assert len(adapter.started) == 1
        assert adapter.started[0].task_id == task_id
        assert adapter.started[0].attempt_id == attempt_id

        repository = application.task_repository
        task = repository.get_task(task_id)
        assert task.status == TaskStatus.EXECUTING
        attempt = next(
            item for item in repository.get_attempts(task_id)
            if str(item.id) == attempt_id
        )
        assert attempt.status == AttemptStatus.RUNNING
        assert attempt.metadata["dispatch_state"] == "started"
        assert attempt.metadata["harness_execution_id"].startswith("live-pg-")

        lease = _read_lease(live_database, task_id)
        assert lease is not None
        assert lease[0] == "live-postgres-integration-worker"
        assert lease[2] is True

        events = repository.list_events(task_id)
        claim = next(
            event for event in events
            if event.event_type == "worker.task_claimed"
        )
        assert claim.payload["authorization_outcome"] == "satisfied"
        assert claim.payload["policy_reference"] == (
            "live-postgres-integration-policy"
        )
    finally:
        application.close()


def test_live_postgres_dispatch_waits_for_durable_authorization_approval(
    live_database, tmp_path,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("external.publish",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        pending = service.run_once()
        assert pending["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None

        repository = application.task_repository
        task = repository.get_task(task_id)
        assert task.status == TaskStatus.WAITING_FOR_APPROVAL
        request_event = next(
            event for event in repository.list_events(task_id)
            if event.event_type == "authorization.approval_requested"
        )
        approved = application.orchestration.approve_task(
            task_id,
            expected_version=task.version,
            approver_id="live-integration-reviewer",
            requirements_covered=("external.publish",),
            policy_reference=request_event.payload["policy_reference"],
            policy_context_fingerprint=request_event.payload[
                "policy_context_fingerprint"
            ],
            reason="Approved for live PostgreSQL integration verification.",
        )
        assert approved.status == TaskStatus.READY
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None

        dispatched = service.run_once()
        assert dispatched["dispatched"] == 1
        assert len(adapter.started) == 1
        assert repository.get_task(task_id).status == TaskStatus.EXECUTING
        lease = _read_lease(live_database, task_id)
        assert lease is not None
        assert lease[0] == "live-postgres-integration-worker"
        assert lease[2] is True
    finally:
        application.close()


def test_live_postgres_denied_policy_never_claims_or_dispatches(
    live_database, tmp_path,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("production.deploy",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        result = service.run_once()

        assert result["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None
        assert application.task_repository.get_task(task_id).status == (
            TaskStatus.FAILED
        )
        events = application.task_repository.list_events(task_id)
        assert any(
            event.event_type == "authorization.denied"
            for event in events
        ) or any(
            event.event_type == "authorization.failed"
            for event in events
        )
    finally:
        application.close()


@pytest.mark.parametrize("invalidation", ("revocation", "policy_change"))
def test_live_postgres_approval_is_invalidated_before_adapter_handoff(
    live_database, tmp_path, invalidation,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("external.publish",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        pending = service.run_once()
        assert pending["dispatched"] == 0
        assert adapter.started == []
        task = application.task_repository.get_task(task_id)
        assert task.status == TaskStatus.WAITING_FOR_APPROVAL
        request_event = next(
            event for event in application.task_repository.list_events(task_id)
            if event.event_type == "authorization.approval_requested"
        )
        approved = application.orchestration.approve_task(
            task_id,
            expected_version=task.version,
            approver_id="live-integration-reviewer",
            requirements_covered=("external.publish",),
            policy_reference=request_event.payload["policy_reference"],
            policy_context_fingerprint=request_event.payload[
                "policy_context_fingerprint"
            ],
            reason="Approve only for invalidation integration verification.",
        )
        assert approved.status == TaskStatus.READY

        if invalidation == "revocation":
            application.orchestration.revoke_authorization(
                task_id,
                expected_version=approved.version,
                actor="live-integration-operator",
                reason="Verify revocation blocks a previously approved dispatch.",
                policy_reference="live-postgres-integration-policy",
            )
        else:
            # Changing the deployment policy changes its fingerprint. The
            # previous approval must not authorize dispatch under new policy.
            policy.policy_id = "live-postgres-integration-policy-v2"

        result = service.run_once()

        assert result["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None
        assert application.task_repository.get_task(task_id).status == (
            TaskStatus.WAITING_FOR_APPROVAL
        )
        events = application.task_repository.list_events(task_id)
        if invalidation == "revocation":
            assert any(
                event.event_type == "authorization.revoked"
                for event in events
            )
        assert sum(
            event.event_type == "authorization.approval_requested"
            for event in events
        ) >= 2
    finally:
        application.close()

def test_worker_service_executes_real_harness_and_persists_result(
    live_database, tmp_path,
):
    """Opt-in end-to-end PostgreSQL -> worker -> native harness verification."""
    if os.environ.get("FRANKENSTEIN_REAL_HARNESS_INTEGRATION") != "1":
        pytest.skip(
            "Set FRANKENSTEIN_REAL_HARNESS_INTEGRATION=1 to launch a real native harness."
        )

    harness_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS", "hermes").strip().lower()
    if harness_id not in {"hermes", "omp"}:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS must be 'hermes' or 'omp'.")
    default_timeout = 420 if harness_id == "hermes" else 660
    try:
        timeout_seconds = int(os.environ.get(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS",
            str(default_timeout),
        ))
    except ValueError:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be an integer.")
    if not 1 <= timeout_seconds <= 1800:
        pytest.fail(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be between 1 and 1800."
        )

    registry = build_default_harness_registry()
    adapter = registry.get_adapter(harness_id)
    assert adapter is not None
    inspection = adapter.inspect()
    assert inspection.availability.value == "available", (
        f"{harness_id} is not available: {inspection.descriptor.diagnostic}"
    )
    # Keep native process logs inside this disposable integration directory.
    adapter.data_dir = tmp_path / "harness-executions"

    marker = f"FRANKENSTEIN_WORKER_E2E_{uuid4().hex.upper()}"
    # Trusted dispatch intentionally fails closed for tasks with no
    # explicit authorization requirements. Give this integration task one
    # deployment-approved capability so it exercises the real authorized path.
    task_id, attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-native-harness-integration-policy",
        worker_id="live-native-harness-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("integration.execute",),
        approval_required=(),
        denied=(),
    )
    application = create_application(
        database_runtime=live_database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    # Replace the default registry with the inspected adapter instance so its
    # execution output is isolated under this test's temporary directory.
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    def request_factory(task, attempt, context_result, events=()):
        return HarnessExecutionRequest(
            task_id=str(task.id),
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt=(
                "Do not use tools, modify files, or execute commands. "
                f"Reply with exactly this marker and nothing else: {marker}"
            ),
            model_id=None,
            metadata={"harness_id": harness_id, "cwd": str(tmp_path)},
        )

    service = None
    try:
        worker = application.create_harness_worker(
            request_factory=request_factory,
            worker_id="live-native-harness-integration-worker",
            lease_seconds=30,
        )
        service = WorkerService(
            worker,
            poll_interval_seconds=0.5,
            max_active_executions=1,
        )
        assert service.start()["ready"] is True
        dispatched = service.run_once()
        assert dispatched["dispatched"] == 1
        assert dispatched["active_execution_count"] == 1

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            service.run_once()
            attempt = next(
                item for item in application.task_repository.get_attempts(task_id)
                if str(item.id) == attempt_id
            )
            if attempt.status in {
                AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
                AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
            }:
                break
            time.sleep(0.5)
        else:
            # Stop the actual native process before failing; never leave a
            # timed-out harness running after the integration schema is dropped.
            application.harness_execution_coordinator.cancel(task_id, attempt_id)
            cleanup_deadline = time.monotonic() + 20
            while time.monotonic() < cleanup_deadline:
                service.run_once()
                current = next(
                    item for item in application.task_repository.get_attempts(task_id)
                    if str(item.id) == attempt_id
                )
                if current.status in {
                    AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
                    AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
                }:
                    break
                time.sleep(0.5)
            pytest.fail(
                f"{harness_id} did not finish within {timeout_seconds} seconds; native cancellation was requested."
            )

        repository = application.task_repository
        task = repository.get_task(task_id)
        attempt = next(
            item for item in repository.get_attempts(task_id)
            if str(item.id) == attempt_id
        )
        persisted = repository.get_execution_result(task_id, attempt_id)
        assert task.status == TaskStatus.COMPLETED
        assert attempt.status == AttemptStatus.SUCCEEDED
        assert attempt.harness_id == harness_id
        assert attempt.metadata["dispatch_state"] == "started"
        assert persisted is not None
        assert persisted.status == AttemptStatus.SUCCEEDED
        assert marker in persisted.output
        assert service.snapshot()["active_execution_count"] == 0
    finally:
        if service is not None:
            try:
                service.request_shutdown()
                if service.snapshot()["active_execution_count"]:
                    service.run_once()
            except Exception:
                pass
        application.close()

def test_worker_reuses_real_harness_session_across_sequential_tasks(
    live_database, tmp_path,
):
    """Opt-in real two-turn session continuity through PostgreSQL and WorkerService."""
    if os.environ.get("FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION") != "1":
        pytest.skip(
            "Set FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION=1 "
            "to run the two-task native session integration."
        )

    harness_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS", "hermes").strip().lower()
    if harness_id not in {"hermes", "omp"}:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS must be 'hermes' or 'omp'.")
    model_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS_MODEL", "Qwen4").strip()
    if not model_id:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_MODEL must not be empty.")
    default_timeout = 420 if harness_id == "hermes" else 660
    try:
        timeout_seconds = int(os.environ.get(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS",
            str(default_timeout),
        ))
    except ValueError:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be an integer.")
    if not 1 <= timeout_seconds <= 1800:
        pytest.fail(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be between 1 and 1800."
        )

    registry = build_default_harness_registry()
    adapter = registry.get_adapter(harness_id)
    assert adapter is not None
    inspection = adapter.inspect()
    assert inspection.availability.value == "available", (
        f"{harness_id} is not available: {inspection.descriptor.diagnostic}"
    )
    adapter.data_dir = tmp_path / "harness-session-executions"

    token = f"FRANKENSTEIN_PRIVATE_SESSION_TOKEN_{uuid4().hex.upper()}"
    first_task_id, first_attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
        model_id=model_id,
    )
    second_task_id, second_attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
        model_id=model_id,
    )

    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-native-session-integration-policy",
        worker_id="live-native-session-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("integration.execute",),
        approval_required=(),
        denied=(),
    )
    application = create_application(
        database_runtime=live_database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    prompts = {
        first_task_id: (
            "Do not use tools, modify files, or execute commands. "
            "Remember this exact private token for the next message in this "
            f"same conversation: {token}. Reply only 'Remembered'."
        ),
        second_task_id: (
            "Do not use tools, modify files, or execute commands. "
            "What exact private token did I ask you to remember in the "
            "previous turn of this same conversation? Reply with only the token."
        ),
    }
    affinity_key = f"live-session-continuity-{uuid4()}"
    started_requests = []
    original_start = adapter.start

    def capture_start(request):
        started_requests.append(request)
        return original_start(request)

    adapter.start = capture_start

    def request_factory(task, attempt, context_result, events=()):
        task_id = str(task.id)
        if task_id not in prompts:
            raise AssertionError(f"Unexpected task dispatched: {task_id}")
        return HarnessExecutionRequest(
            task_id=task_id,
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt=prompts[task_id],
            model_id=model_id,
            metadata={
                "harness_id": harness_id,
                "model": model_id,
                "cwd": str(tmp_path),
                "native_session_affinity_key": affinity_key,
            },
        )

    service = None
    try:
        worker = application.create_harness_worker(
            request_factory=request_factory,
            worker_id="live-native-session-integration-worker",
            lease_seconds=30,
        )
        service = WorkerService(
            worker,
            poll_interval_seconds=0.5,
            max_active_executions=1,
        )
        assert service.start()["ready"] is True
        first_dispatch = service.run_once()
        assert first_dispatch["dispatched"] == 1
        assert first_dispatch["active_execution_count"] == 1

        deadline = time.monotonic() + (timeout_seconds * 2) + 60
        terminal = {
            AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
            AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
        }
        while time.monotonic() < deadline:
            service.run_once()
            first_attempt = next(
                item for item in application.task_repository.get_attempts(first_task_id)
                if str(item.id) == first_attempt_id
            )
            second_attempt = next(
                item for item in application.task_repository.get_attempts(second_task_id)
                if str(item.id) == second_attempt_id
            )
            if first_attempt.status in terminal and second_attempt.status in terminal:
                break
            time.sleep(0.5)
        else:
            for task_id, attempt_id in (
                (first_task_id, first_attempt_id),
                (second_task_id, second_attempt_id),
            ):
                current = next(
                    item for item in application.task_repository.get_attempts(task_id)
                    if str(item.id) == attempt_id
                )
                if current.status not in terminal:
                    application.harness_execution_coordinator.cancel(task_id, attempt_id)
            cleanup_deadline = time.monotonic() + 30
            while time.monotonic() < cleanup_deadline:
                service.run_once()
                statuses = [
                    next(
                        item for item in application.task_repository.get_attempts(task_id)
                        if str(item.id) == attempt_id
                    ).status
                    for task_id, attempt_id in (
                        (first_task_id, first_attempt_id),
                        (second_task_id, second_attempt_id),
                    )
                ]
                if all(status in terminal for status in statuses):
                    break
                time.sleep(0.5)
            pytest.fail(
                f"{harness_id} did not complete both session turns within "
                f"{(timeout_seconds * 2) + 60} seconds; native cancellation was requested."
            )

        repository = application.task_repository
        first_attempt = next(
            item for item in repository.get_attempts(first_task_id)
            if str(item.id) == first_attempt_id
        )
        second_attempt = next(
            item for item in repository.get_attempts(second_task_id)
            if str(item.id) == second_attempt_id
        )
        first_result = repository.get_execution_result(first_task_id, first_attempt_id)
        second_result = repository.get_execution_result(second_task_id, second_attempt_id)

        assert repository.get_task(first_task_id).status == TaskStatus.COMPLETED
        assert repository.get_task(second_task_id).status == TaskStatus.COMPLETED
        assert first_attempt.status == AttemptStatus.SUCCEEDED
        assert second_attempt.status == AttemptStatus.SUCCEEDED
        assert first_result is not None and first_result.status == AttemptStatus.SUCCEEDED
        assert second_result is not None and second_result.status == AttemptStatus.SUCCEEDED
        assert len(started_requests) == 2
        assert [request.task_id for request in started_requests] == [
            first_task_id, second_task_id,
        ]

        first_session_id = first_attempt.metadata.get("native_session_id")
        second_session_id = second_attempt.metadata.get("native_session_id")
        assert isinstance(first_session_id, str) and first_session_id
        assert second_session_id == first_session_id
        assert started_requests[1].metadata.get("native_session_id") == first_session_id
        assert token in second_result.output
        assert service.snapshot()["active_execution_count"] == 0
    finally:
        if service is not None:
            try:
                service.request_shutdown()
                if service.snapshot()["active_execution_count"]:
                    service.run_once()
            except Exception:
                pass
        application.close()



def test_supervisor_terminal_ack_is_idempotent_and_rejects_conflicts(live_database):
    task_id = uuid4()
    attempt_id = uuid4()
    execution_id = f"supervisor-{uuid4().hex}"
    now = datetime.now(timezone.utc)
    metadata = {"harness_execution_id": execution_id}
    request = {
        "request": "supervisor terminal acknowledgement integration test",
        "intended_outcome": "",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": None,
        "checkout_id": None,
        "user_constraints": [],
        "authorization_requirements": [],
    }

    with live_database.connect(purpose="task.create") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO "{live_database.settings.schema}".frank_tasks (
                    id, status, request, state, version, attempt_count,
                    current_attempt_id, created_at, updated_at
                ) VALUES (%s, 'completed', %s::jsonb, '{{}}'::jsonb, 2, 1, %s, %s, %s)
                """,
                (str(task_id), json.dumps(request), str(attempt_id), now, now),
            )
            cursor.execute(
                f"""
                INSERT INTO "{live_database.settings.schema}".frank_execution_attempts (
                    id, task_id, attempt_number, status, role_id, harness_id,
                    model_id, metadata, started_at, finished_at, created_at
                ) VALUES (%s, %s, 1, 'succeeded', 'integration', 'hermes',
                          'integration-model', %s::jsonb, %s, %s, %s)
                """,
                (
                    str(attempt_id), str(task_id), json.dumps(metadata),
                    now, now, now,
                ),
            )

    store = PostgresSupervisorReconciliationStore(live_database)
    values = {
        "execution_id": execution_id,
        "task_id": str(task_id),
        "attempt_id": str(attempt_id),
        "journal_sequence": 3,
        "journal_sha256": "a" * 64,
        "capture_sequence": 7,
    }
    assert store.persist_terminal_ack(**values) is True
    assert store.persist_terminal_ack(**values) is True

    with pytest.raises(SupervisorReconciliationError, match="Conflicting durable acknowledgement"):
        store.persist_terminal_ack(**{**values, "journal_sha256": "b" * 64})

    with live_database.connect(purpose="supervisor.terminal_ack") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT count(*)
                FROM "{live_database.settings.schema}".frank_supervisor_reconciliations
                WHERE execution_id = %s
                """,
                (execution_id,),
            )
            assert cursor.fetchone()[0] == 1
    assert str(candidate.id) == str(task_id)

    cleaned = coordinator.recover_expired_leases()
    assert task_id not in cleaned

    with live_database.connect(purpose="worker.recovery") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT payload
                FROM "{live_database.settings.schema}".frank_task_events
                WHERE task_id = %s
                  AND event_type = 'worker.lease_expiry_recovery_deferred'
                """,
                (str(task_id),),
            )
            payload = cursor.fetchone()[0]
    assert payload["classification"] == "existing_detached_supervisor_execution"
    assert payload["recovery_action"] == "claim_existing_execution"
    assert payload["new_dispatch"] is False

    lease = coordinator.claim_recoverable_task(
        "detached-recovery-worker", lease_seconds=30, task_id=task_id,
    )
    assert lease is not None
    assert lease.task_id == task_id
    assert lease.worker_id == "detached-recovery-worker"
    assert str(metadata["harness_execution_id"])


def test_process_local_hermes_execution_is_not_eligible_for_detached_recovery(
    live_database,
):
    task_id, _, _ = _insert_recoverable_execution(
        live_database, harness_id="hermes", detached_supervisor=False,
    )
    coordinator = WorkerCoordinator(live_database)

    assert coordinator.peek_recoverable_task() is None
    assert coordinator.claim_recoverable_task(
        "detached-recovery-worker", lease_seconds=30, task_id=task_id,
    ) is None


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


def _insert_ready_task_with_attempt(
    database: DatabaseRuntime,
    *,
    authorization_requirements: tuple[str, ...],
    harness_id: str = "codex",
    model_id: str = "integration-model",
):
    task_id = uuid4()
    attempt_id = uuid4()
    now = datetime.now(timezone.utc)
    request = {
        "request": "live PostgreSQL authorized worker dispatch integration test",
        "intended_outcome": "verify durable authorization before adapter handoff",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": None,
        "checkout_id": None,
        "user_constraints": [],
        "authorization_requirements": list(authorization_requirements),
    }
    with database.connect(purpose="task.create") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_tasks (
                    id, status, request, state, version, attempt_count,
                    current_attempt_id, created_at, updated_at
                ) VALUES (%s, 'ready', %s::jsonb, '{{}}'::jsonb, 0, 1, %s, %s, %s)
                """,
                (str(task_id), json.dumps(request), str(attempt_id), now, now),
            )
            cursor.execute(
                f"""
                INSERT INTO "{database.settings.schema}".frank_execution_attempts (
                    id, task_id, attempt_number, status, role_id, harness_id,
                    model_id, metadata, created_at
                ) VALUES (%s, %s, 1, 'queued', 'integration', %s,
                          %s, '{{}}'::jsonb, %s)
                """,
                (str(attempt_id), str(task_id), harness_id, model_id, now),
            )
    return str(task_id), str(attempt_id)


class _LiveDispatchAdapter:
    identifier = "codex"

    def __init__(self):
        self.started = []

    def inspect(self):
        raise AssertionError("Live dispatch test does not perform discovery.")

    def start(self, request):
        execution_id = f"live-pg-{uuid4()}"
        self.started.append(request)
        return HarnessExecution(
            execution_id=execution_id,
            harness_id=self.identifier,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
        )

    def get_result(self, execution_id):
        return HarnessExecutionResult(
            execution_id=execution_id,
            status="running",
            output="",
        )

    def cancel(self, execution_id):
        return None


def _live_worker_runtime(database, adapter, policy, tmp_path):
    application = create_application(
        database_runtime=database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    registry = HarnessRegistry(
        specs=(HarnessSpec("codex", "Codex"),),
        adapters=(adapter,),
    )
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    def request_factory(task, attempt, context_result, events=()):
        return HarnessExecutionRequest(
            task_id=str(task.id),
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt="Perform only the deterministic live PostgreSQL integration action.",
            model_id=attempt.model_id,
            metadata={
                "harness_id": "codex",
                "cwd": str(tmp_path),
            },
        )

    worker = application.create_harness_worker(
        request_factory=request_factory,
        worker_id="live-postgres-integration-worker",
        lease_seconds=30,
    )
    return application, WorkerService(worker, max_active_executions=1)


def test_worker_service_dispatches_authorized_attempt_through_live_postgres(
    live_database, tmp_path,
):
    task_id, attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("project.read", "code.modify"),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        assert service.start()["ready"] is True
        result = service.run_once()

        assert result["dispatched"] == 1
        assert result["active_execution_count"] == 1
        assert len(adapter.started) == 1
        assert adapter.started[0].task_id == task_id
        assert adapter.started[0].attempt_id == attempt_id

        repository = application.task_repository
        task = repository.get_task(task_id)
        assert task.status == TaskStatus.EXECUTING
        attempt = next(
            item for item in repository.get_attempts(task_id)
            if str(item.id) == attempt_id
        )
        assert attempt.status == AttemptStatus.RUNNING
        assert attempt.metadata["dispatch_state"] == "started"
        assert attempt.metadata["harness_execution_id"].startswith("live-pg-")

        lease = _read_lease(live_database, task_id)
        assert lease is not None
        assert lease[0] == "live-postgres-integration-worker"
        assert lease[2] is True

        events = repository.list_events(task_id)
        claim = next(
            event for event in events
            if event.event_type == "worker.task_claimed"
        )
        assert claim.payload["authorization_outcome"] == "satisfied"
        assert claim.payload["policy_reference"] == (
            "live-postgres-integration-policy"
        )
    finally:
        application.close()


def test_live_postgres_dispatch_waits_for_durable_authorization_approval(
    live_database, tmp_path,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("external.publish",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        pending = service.run_once()
        assert pending["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None

        repository = application.task_repository
        task = repository.get_task(task_id)
        assert task.status == TaskStatus.WAITING_FOR_APPROVAL
        request_event = next(
            event for event in repository.list_events(task_id)
            if event.event_type == "authorization.approval_requested"
        )
        approved = application.orchestration.approve_task(
            task_id,
            expected_version=task.version,
            approver_id="live-integration-reviewer",
            requirements_covered=("external.publish",),
            policy_reference=request_event.payload["policy_reference"],
            policy_context_fingerprint=request_event.payload[
                "policy_context_fingerprint"
            ],
            reason="Approved for live PostgreSQL integration verification.",
        )
        assert approved.status == TaskStatus.READY
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None

        dispatched = service.run_once()
        assert dispatched["dispatched"] == 1
        assert len(adapter.started) == 1
        assert repository.get_task(task_id).status == TaskStatus.EXECUTING
        lease = _read_lease(live_database, task_id)
        assert lease is not None
        assert lease[0] == "live-postgres-integration-worker"
        assert lease[2] is True
    finally:
        application.close()


def test_live_postgres_denied_policy_never_claims_or_dispatches(
    live_database, tmp_path,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("production.deploy",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        result = service.run_once()

        assert result["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None
        assert application.task_repository.get_task(task_id).status == (
            TaskStatus.FAILED
        )
        events = application.task_repository.list_events(task_id)
        assert any(
            event.event_type == "authorization.denied"
            for event in events
        ) or any(
            event.event_type == "authorization.failed"
            for event in events
        )
    finally:
        application.close()


@pytest.mark.parametrize("invalidation", ("revocation", "policy_change"))
def test_live_postgres_approval_is_invalidated_before_adapter_handoff(
    live_database, tmp_path, invalidation,
):
    task_id, _ = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("external.publish",),
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-postgres-integration-policy",
        worker_id="live-postgres-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("project.read", "code.modify"),
        approval_required=("external.publish",),
        denied=("production.deploy",),
    )
    adapter = _LiveDispatchAdapter()
    application, service = _live_worker_runtime(
        live_database, adapter, policy, tmp_path
    )
    try:
        service.start()
        pending = service.run_once()
        assert pending["dispatched"] == 0
        assert adapter.started == []
        task = application.task_repository.get_task(task_id)
        assert task.status == TaskStatus.WAITING_FOR_APPROVAL
        request_event = next(
            event for event in application.task_repository.list_events(task_id)
            if event.event_type == "authorization.approval_requested"
        )
        approved = application.orchestration.approve_task(
            task_id,
            expected_version=task.version,
            approver_id="live-integration-reviewer",
            requirements_covered=("external.publish",),
            policy_reference=request_event.payload["policy_reference"],
            policy_context_fingerprint=request_event.payload[
                "policy_context_fingerprint"
            ],
            reason="Approve only for invalidation integration verification.",
        )
        assert approved.status == TaskStatus.READY

        if invalidation == "revocation":
            application.orchestration.revoke_authorization(
                task_id,
                expected_version=approved.version,
                actor="live-integration-operator",
                reason="Verify revocation blocks a previously approved dispatch.",
                policy_reference="live-postgres-integration-policy",
            )
        else:
            # Changing the deployment policy changes its fingerprint. The
            # previous approval must not authorize dispatch under new policy.
            policy.policy_id = "live-postgres-integration-policy-v2"

        result = service.run_once()

        assert result["dispatched"] == 0
        assert adapter.started == []
        assert _read_lease(live_database, task_id) is None
        assert application.task_repository.get_task(task_id).status == (
            TaskStatus.WAITING_FOR_APPROVAL
        )
        events = application.task_repository.list_events(task_id)
        if invalidation == "revocation":
            assert any(
                event.event_type == "authorization.revoked"
                for event in events
            )
        assert sum(
            event.event_type == "authorization.approval_requested"
            for event in events
        ) >= 2
    finally:
        application.close()

def test_worker_service_executes_real_harness_and_persists_result(
    live_database, tmp_path,
):
    """Opt-in end-to-end PostgreSQL -> worker -> native harness verification."""
    if os.environ.get("FRANKENSTEIN_REAL_HARNESS_INTEGRATION") != "1":
        pytest.skip(
            "Set FRANKENSTEIN_REAL_HARNESS_INTEGRATION=1 to launch a real native harness."
        )

    harness_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS", "hermes").strip().lower()
    if harness_id not in {"hermes", "omp"}:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS must be 'hermes' or 'omp'.")
    default_timeout = 420 if harness_id == "hermes" else 660
    try:
        timeout_seconds = int(os.environ.get(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS",
            str(default_timeout),
        ))
    except ValueError:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be an integer.")
    if not 1 <= timeout_seconds <= 1800:
        pytest.fail(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be between 1 and 1800."
        )

    registry = build_default_harness_registry()
    adapter = registry.get_adapter(harness_id)
    assert adapter is not None
    inspection = adapter.inspect()
    assert inspection.availability.value == "available", (
        f"{harness_id} is not available: {inspection.descriptor.diagnostic}"
    )
    # Keep native process logs inside this disposable integration directory.
    adapter.data_dir = tmp_path / "harness-executions"

    marker = f"FRANKENSTEIN_WORKER_E2E_{uuid4().hex.upper()}"
    # Trusted dispatch intentionally fails closed for tasks with no
    # explicit authorization requirements. Give this integration task one
    # deployment-approved capability so it exercises the real authorized path.
    task_id, attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
    )
    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-native-harness-integration-policy",
        worker_id="live-native-harness-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("integration.execute",),
        approval_required=(),
        denied=(),
    )
    application = create_application(
        database_runtime=live_database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    # Replace the default registry with the inspected adapter instance so its
    # execution output is isolated under this test's temporary directory.
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    def request_factory(task, attempt, context_result, events=()):
        return HarnessExecutionRequest(
            task_id=str(task.id),
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt=(
                "Do not use tools, modify files, or execute commands. "
                f"Reply with exactly this marker and nothing else: {marker}"
            ),
            model_id=None,
            metadata={"harness_id": harness_id, "cwd": str(tmp_path)},
        )

    service = None
    try:
        worker = application.create_harness_worker(
            request_factory=request_factory,
            worker_id="live-native-harness-integration-worker",
            lease_seconds=30,
        )
        service = WorkerService(
            worker,
            poll_interval_seconds=0.5,
            max_active_executions=1,
        )
        assert service.start()["ready"] is True
        dispatched = service.run_once()
        assert dispatched["dispatched"] == 1
        assert dispatched["active_execution_count"] == 1

        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            service.run_once()
            attempt = next(
                item for item in application.task_repository.get_attempts(task_id)
                if str(item.id) == attempt_id
            )
            if attempt.status in {
                AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
                AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
            }:
                break
            time.sleep(0.5)
        else:
            # Stop the actual native process before failing; never leave a
            # timed-out harness running after the integration schema is dropped.
            application.harness_execution_coordinator.cancel(task_id, attempt_id)
            cleanup_deadline = time.monotonic() + 20
            while time.monotonic() < cleanup_deadline:
                service.run_once()
                current = next(
                    item for item in application.task_repository.get_attempts(task_id)
                    if str(item.id) == attempt_id
                )
                if current.status in {
                    AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
                    AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
                }:
                    break
                time.sleep(0.5)
            pytest.fail(
                f"{harness_id} did not finish within {timeout_seconds} seconds; native cancellation was requested."
            )

        repository = application.task_repository
        task = repository.get_task(task_id)
        attempt = next(
            item for item in repository.get_attempts(task_id)
            if str(item.id) == attempt_id
        )
        persisted = repository.get_execution_result(task_id, attempt_id)
        assert task.status == TaskStatus.COMPLETED
        assert attempt.status == AttemptStatus.SUCCEEDED
        assert attempt.harness_id == harness_id
        assert attempt.metadata["dispatch_state"] == "started"
        assert persisted is not None
        assert persisted.status == AttemptStatus.SUCCEEDED
        assert marker in persisted.output
        assert service.snapshot()["active_execution_count"] == 0
    finally:
        if service is not None:
            try:
                service.request_shutdown()
                if service.snapshot()["active_execution_count"]:
                    service.run_once()
            except Exception:
                pass
        application.close()

def test_worker_reuses_real_harness_session_across_sequential_tasks(
    live_database, tmp_path,
):
    """Opt-in real two-turn session continuity through PostgreSQL and WorkerService."""
    if os.environ.get("FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION") != "1":
        pytest.skip(
            "Set FRANKENSTEIN_REAL_HARNESS_SESSION_INTEGRATION=1 "
            "to run the two-task native session integration."
        )

    harness_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS", "hermes").strip().lower()
    if harness_id not in {"hermes", "omp"}:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS must be 'hermes' or 'omp'.")
    model_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS_MODEL", "Qwen4").strip()
    if not model_id:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_MODEL must not be empty.")
    default_timeout = 420 if harness_id == "hermes" else 660
    try:
        timeout_seconds = int(os.environ.get(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS",
            str(default_timeout),
        ))
    except ValueError:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be an integer.")
    if not 1 <= timeout_seconds <= 1800:
        pytest.fail(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS must be between 1 and 1800."
        )

    registry = build_default_harness_registry()
    adapter = registry.get_adapter(harness_id)
    assert adapter is not None
    inspection = adapter.inspect()
    assert inspection.availability.value == "available", (
        f"{harness_id} is not available: {inspection.descriptor.diagnostic}"
    )
    adapter.data_dir = tmp_path / "harness-session-executions"

    token = f"FRANKENSTEIN_PRIVATE_SESSION_TOKEN_{uuid4().hex.upper()}"
    first_task_id, first_attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
        model_id=model_id,
    )
    second_task_id, second_attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
        model_id=model_id,
    )

    policy = JsonTaskAuthorizationPolicy(
        policy_id="live-native-session-integration-policy",
        worker_id="live-native-session-integration-worker",
        identity_id="integration-deployment",
        role="integration-worker",
        satisfied=("integration.execute",),
        approval_required=(),
        denied=(),
    )
    application = create_application(
        database_runtime=live_database,
        auto_activate_integrations=False,
        authorization_evaluator=policy,
        policy_context_provider=policy.policy_context,
    )
    application.harness_execution_coordinator = HarnessExecutionCoordinator(
        repository=application.task_repository,
        registry=registry,
    )

    prompts = {
        first_task_id: (
            "Do not use tools, modify files, or execute commands. "
            "Remember this exact private token for the next message in this "
            f"same conversation: {token}. Reply only 'Remembered'."
        ),
        second_task_id: (
            "Do not use tools, modify files, or execute commands. "
            "What exact private token did I ask you to remember in the "
            "previous turn of this same conversation? Reply with only the token."
        ),
    }
    affinity_key = f"live-session-continuity-{uuid4()}"
    started_requests = []
    original_start = adapter.start

    def capture_start(request):
        started_requests.append(request)
        return original_start(request)

    adapter.start = capture_start

    def request_factory(task, attempt, context_result, events=()):
        task_id = str(task.id)
        if task_id not in prompts:
            raise AssertionError(f"Unexpected task dispatched: {task_id}")
        return HarnessExecutionRequest(
            task_id=task_id,
            attempt_id=str(attempt.id),
            role_id=attempt.role_id or "integration",
            prompt=prompts[task_id],
            model_id=model_id,
            metadata={
                "harness_id": harness_id,
                "model": model_id,
                "cwd": str(tmp_path),
                "native_session_affinity_key": affinity_key,
            },
        )

    service = None
    try:
        worker = application.create_harness_worker(
            request_factory=request_factory,
            worker_id="live-native-session-integration-worker",
            lease_seconds=30,
        )
        service = WorkerService(
            worker,
            poll_interval_seconds=0.5,
            max_active_executions=1,
        )
        assert service.start()["ready"] is True
        first_dispatch = service.run_once()
        assert first_dispatch["dispatched"] == 1
        assert first_dispatch["active_execution_count"] == 1

        deadline = time.monotonic() + (timeout_seconds * 2) + 60
        terminal = {
            AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
            AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
        }
        while time.monotonic() < deadline:
            service.run_once()
            first_attempt = next(
                item for item in application.task_repository.get_attempts(first_task_id)
                if str(item.id) == first_attempt_id
            )
            second_attempt = next(
                item for item in application.task_repository.get_attempts(second_task_id)
                if str(item.id) == second_attempt_id
            )
            if first_attempt.status in terminal and second_attempt.status in terminal:
                break
            time.sleep(0.5)
        else:
            for task_id, attempt_id in (
                (first_task_id, first_attempt_id),
                (second_task_id, second_attempt_id),
            ):
                current = next(
                    item for item in application.task_repository.get_attempts(task_id)
                    if str(item.id) == attempt_id
                )
                if current.status not in terminal:
                    application.harness_execution_coordinator.cancel(task_id, attempt_id)
            cleanup_deadline = time.monotonic() + 30
            while time.monotonic() < cleanup_deadline:
                service.run_once()
                statuses = [
                    next(
                        item for item in application.task_repository.get_attempts(task_id)
                        if str(item.id) == attempt_id
                    ).status
                    for task_id, attempt_id in (
                        (first_task_id, first_attempt_id),
                        (second_task_id, second_attempt_id),
                    )
                ]
                if all(status in terminal for status in statuses):
                    break
                time.sleep(0.5)
            pytest.fail(
                f"{harness_id} did not complete both session turns within "
                f"{(timeout_seconds * 2) + 60} seconds; native cancellation was requested."
            )

        repository = application.task_repository
        first_attempt = next(
            item for item in repository.get_attempts(first_task_id)
            if str(item.id) == first_attempt_id
        )
        second_attempt = next(
            item for item in repository.get_attempts(second_task_id)
            if str(item.id) == second_attempt_id
        )
        first_result = repository.get_execution_result(first_task_id, first_attempt_id)
        second_result = repository.get_execution_result(second_task_id, second_attempt_id)

        assert repository.get_task(first_task_id).status == TaskStatus.COMPLETED
        assert repository.get_task(second_task_id).status == TaskStatus.COMPLETED
        assert first_attempt.status == AttemptStatus.SUCCEEDED
        assert second_attempt.status == AttemptStatus.SUCCEEDED
        assert first_result is not None and first_result.status == AttemptStatus.SUCCEEDED
        assert second_result is not None and second_result.status == AttemptStatus.SUCCEEDED
        assert len(started_requests) == 2
        assert [request.task_id for request in started_requests] == [
            first_task_id, second_task_id,
        ]

        first_session_id = first_attempt.metadata.get("native_session_id")
        second_session_id = second_attempt.metadata.get("native_session_id")
        assert isinstance(first_session_id, str) and first_session_id
        assert second_session_id == first_session_id
        assert started_requests[1].metadata.get("native_session_id") == first_session_id
        assert token in second_result.output
        assert service.snapshot()["active_execution_count"] == 0
    finally:
        if service is not None:
            try:
                service.request_shutdown()
                if service.snapshot()["active_execution_count"]:
                    service.run_once()
            except Exception:
                pass
        application.close()



def test_supervisor_terminal_ack_is_idempotent_and_rejects_conflicts(live_database):
    task_id = uuid4()
    attempt_id = uuid4()
    execution_id = f"supervisor-{uuid4().hex}"
    now = datetime.now(timezone.utc)
    metadata = {"harness_execution_id": execution_id}
    request = {
        "request": "supervisor terminal acknowledgement integration test",
        "intended_outcome": "",
        "explicit_requirements": [],
        "acceptance_criteria": [],
        "project_id": None,
        "checkout_id": None,
        "user_constraints": [],
        "authorization_requirements": [],
    }

    with live_database.connect(purpose="task.create") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO "{live_database.settings.schema}".frank_tasks (
                    id, status, request, state, version, attempt_count,
                    current_attempt_id, created_at, updated_at
                ) VALUES (%s, 'completed', %s::jsonb, '{{}}'::jsonb, 2, 1, %s, %s, %s)
                """,
                (str(task_id), json.dumps(request), str(attempt_id), now, now),
            )
            cursor.execute(
                f"""
                INSERT INTO "{live_database.settings.schema}".frank_execution_attempts (
                    id, task_id, attempt_number, status, role_id, harness_id,
                    model_id, metadata, started_at, finished_at, created_at
                ) VALUES (%s, %s, 1, 'succeeded', 'integration', 'hermes',
                          'integration-model', %s::jsonb, %s, %s, %s)
                """,
                (
                    str(attempt_id), str(task_id), json.dumps(metadata),
                    now, now, now,
                ),
            )

    store = PostgresSupervisorReconciliationStore(live_database)
    values = {
        "execution_id": execution_id,
        "task_id": str(task_id),
        "attempt_id": str(attempt_id),
        "journal_sequence": 3,
        "journal_sha256": "a" * 64,
        "capture_sequence": 7,
    }
    assert store.persist_terminal_ack(**values) is True
    assert store.persist_terminal_ack(**values) is True

    with pytest.raises(SupervisorReconciliationError, match="Conflicting durable acknowledgement"):
        store.persist_terminal_ack(**{**values, "journal_sha256": "b" * 64})

    with live_database.connect(purpose="supervisor.terminal_ack") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT count(*)
                FROM "{live_database.settings.schema}".frank_supervisor_reconciliations
                WHERE execution_id = %s
                """,
                (execution_id,),
            )
            assert cursor.fetchone()[0] == 1


def test_windows_worker_process_restart_reattaches_real_detached_supervisor(
    live_database, tmp_path,
):
    """Kill a real worker process and prove a replacement reattaches without redispatch."""
    if os.name != "nt":
        pytest.skip("Native detached-supervisor restart acceptance requires Windows.")
    if os.environ.get("FRANKENSTEIN_WINDOWS_SUPERVISOR_RESTART_ACCEPTANCE") != "1":
        pytest.skip(
            "Set FRANKENSTEIN_WINDOWS_SUPERVISOR_RESTART_ACCEPTANCE=1 "
            "to run the destructive worker-process restart acceptance."
        )

    harness_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS", "hermes").strip().lower()
    if harness_id not in {"hermes", "omp"}:
        pytest.fail("FRANKENSTEIN_REAL_HARNESS must be hermes or omp.")

    required = {
        "FRANKENSTEIN_SUPERVISOR_DEPLOYMENT_CONFIG":
            os.environ.get("FRANKENSTEIN_SUPERVISOR_DEPLOYMENT_CONFIG"),
        "FRANKENSTEIN_SUPERVISOR_ROOT_ID":
            os.environ.get("FRANKENSTEIN_SUPERVISOR_ROOT_ID"),
        "FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_VOLUME_SERIAL":
            os.environ.get("FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_VOLUME_SERIAL"),
        "FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_FILE_INDEX":
            os.environ.get("FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_FILE_INDEX"),
        "FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_DACL_SDDL":
            os.environ.get("FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_DACL_SDDL"),
        "FRANKENSTEIN_SUPERVISOR_TRUSTED_FILE_DACL_SDDL":
            os.environ.get("FRANKENSTEIN_SUPERVISOR_TRUSTED_FILE_DACL_SDDL"),
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        pytest.fail("Missing installed supervisor trust settings: " + ", ".join(missing))

    try:
        timeout_seconds = int(os.environ.get(
            "FRANKENSTEIN_REAL_HARNESS_TIMEOUT_SECONDS", "900",
        ))
        first_output_timeout_seconds = int(os.environ.get(
            "FRANKENSTEIN_SUPERVISOR_FIRST_OUTPUT_TIMEOUT_SECONDS",
            "720" if harness_id == "hermes" else "900",
        ))
        volume_serial = int(required[
            "FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_VOLUME_SERIAL"
        ])
        directory_file_index = int(required[
            "FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_FILE_INDEX"
        ])
    except ValueError:
        pytest.fail("Supervisor trust identities and timeout must be integers.")
    if not 60 <= timeout_seconds <= 1800:
        pytest.fail("Restart acceptance timeout must be between 60 and 1800 seconds.")
    if not 60 <= first_output_timeout_seconds <= 1800:
        pytest.fail(
            "Supervisor first-output timeout must be between 60 and 1800 seconds."
        )
    if first_output_timeout_seconds > timeout_seconds:
        pytest.fail(
            "Supervisor first-output timeout cannot exceed the overall harness timeout."
        )

    deployment_path = Path(required["FRANKENSTEIN_SUPERVISOR_DEPLOYMENT_CONFIG"]).resolve()
    if not deployment_path.is_file():
        pytest.fail("Configured trusted supervisor deployment file does not exist.")
    database_config_root_value = os.environ.get("FRANKENSTEIN_SUPERVISOR_DATABASE_CONFIG_ROOT")
    database_config_root = (
        Path(database_config_root_value).resolve()
        if database_config_root_value else None
    )
    model_id = os.environ.get("FRANKENSTEIN_REAL_HARNESS_MODEL", "Qwen4").strip()
    worker_id = f"restart-acceptance-{uuid4().hex}"
    marker = f"FRANKENSTEIN_RESTART_ACCEPTANCE_{uuid4().hex.upper()}"
    task_id, attempt_id = _insert_ready_task_with_attempt(
        live_database,
        authorization_requirements=("integration.execute",),
        harness_id=harness_id,
        model_id=model_id,
    )
    helper = Path(__file__).with_name("windows_supervisor_restart_worker.py")
    repository_root = Path(__file__).resolve().parents[1]
    harness_workspace = tmp_path / "isolated-harness-workspace"
    harness_workspace.mkdir()
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(repository_root) + os.pathsep + environment.get(
        "PYTHONPATH", "",
    )

    def launch_worker(label: str):
        ready_file = tmp_path / f"{label}.ready.json"
        status_file = tmp_path / f"{label}.status.json"
        stop_file = tmp_path / f"{label}.stop"
        log_path = tmp_path / f"{label}.log"
        command = [
            sys.executable, str(helper),
            "--schema", live_database.settings.schema,
            "--worker-id", worker_id,
            "--harness-id", harness_id,
            "--task-id", task_id,
            "--attempt-id", attempt_id,
            "--marker", marker,
            "--ready-file", str(ready_file),
            "--status-file", str(status_file),
            "--stop-file", str(stop_file),
            "--deployment-config", str(deployment_path),
            "--root-id", required["FRANKENSTEIN_SUPERVISOR_ROOT_ID"],
            "--trusted-volume-serial", str(volume_serial),
            "--trusted-file-index", str(directory_file_index),
            "--trusted-directory-dacl",
            required["FRANKENSTEIN_SUPERVISOR_TRUSTED_DIRECTORY_DACL_SDDL"],
            "--trusted-file-dacl",
            required["FRANKENSTEIN_SUPERVISOR_TRUSTED_FILE_DACL_SDDL"],
            "--working-directory", str(harness_workspace),
            "--model-id", model_id,
        ]
        if database_config_root is not None:
            command.extend(["--database-config-root", str(database_config_root)])
        log = log_path.open("w", encoding="utf-8")
        process = subprocess.Popen(
            command,
            cwd=repository_root,
            env=environment,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        return process, log, ready_file, log_path, stop_file, status_file

    overall_deadline = time.monotonic() + timeout_seconds

    def wait_until(predicate, description: str, *, seconds: float):
        phase_deadline = time.monotonic() + seconds
        deadline = min(phase_deadline, overall_deadline)
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(0.4)
        if time.monotonic() >= overall_deadline:
            raise AssertionError(
                f"Overall {timeout_seconds}-second restart acceptance deadline "
                f"expired while waiting for {description}."
            )
        raise AssertionError(f"Timed out waiting for {description}.")

    def read_attempt():
        attempts = PostgresTaskRepository(live_database).get_attempts(task_id)
        return next(item for item in attempts if str(item.id) == attempt_id)

    def log_text(path: Path) -> str:
        try:
            return path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return ""

    # Every failure path below is enriched with one consistent snapshot. This
    # includes early replacement-startup/reconnect failures, not only ACK timeouts.
    phase = "acceptance_initialization"
    original_execution_id = None
    output_store = None
    first = replacement = None
    first_log = replacement_log = None
    first_stop = replacement_stop = None
    first_status_file = replacement_status_file = None
    first_log_path = replacement_log_path = None
    def failure_report(exc: BaseException) -> str:
        lines = [
            "NATIVE WINDOWS SUPERVISOR RESTART ACCEPTANCE FAILURE",
            f"phase={phase}",
            f"exception_type={type(exc).__name__}",
            f"exception={str(exc)[:2000]}",
            "traceback:",
            traceback.format_exc()[-12000:],
        ]
        try:
            repository = PostgresTaskRepository(live_database)
            task = repository.get_task(task_id)
            attempts = repository.get_attempts(task_id)
            current = next(
                (item for item in attempts if str(item.id) == attempt_id),
                None,
            )
            lines.extend([
                f"task_status={getattr(task.status, 'value', task.status)}",
                f"attempt_count={len(attempts)}",
                f"attempt_status={getattr(getattr(current, 'status', None), 'value', getattr(current, 'status', None))}",
                f"attempt_metadata={getattr(current, 'metadata', None)!r}",
            ])
        except Exception as snapshot_exc:
            lines.append(
                f"database_snapshot_error={type(snapshot_exc).__name__}: "
                f"{str(snapshot_exc)[:500]}"
            )
        if original_execution_id:
            try:
                with live_database.connect(purpose="supervisor.terminal_ack") as connection:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f"""SELECT state, task_id::text, attempt_id::text,
                                       harness_id, root_id, endpoint_id, supervisor_pid,
                                       created_at, acknowledged_at
                                FROM "{live_database.settings.schema}".frank_supervisor_terminal_ack_outbox
                                WHERE execution_id=%s""",
                            (original_execution_id,),
                        )
                        ack = cursor.fetchone()
                lines.append(f"ack_outbox={ack!r}")
            except Exception as snapshot_exc:
                lines.append(
                    f"ack_outbox_snapshot_error={type(snapshot_exc).__name__}: "
                    f"{str(snapshot_exc)[:500]}"
                )
            if output_store is not None:
                try:
                    payload = output_store.output_bytes()
                    lines.append(f"durable_output_bytes={len(payload)}")
                    lines.append(
                        "durable_output_tail="
                        + repr(payload[-1200:].decode("utf-8", errors="replace"))
                    )
                except Exception as snapshot_exc:
                    lines.append(
                        f"durable_output_snapshot_error={type(snapshot_exc).__name__}: "
                        f"{str(snapshot_exc)[:500]}"
                    )
        for label, status_path in (
            ("initial_worker_health", first_status_file),
            ("replacement_worker_health", replacement_status_file),
        ):
            if status_path is not None:
                try:
                    lines.append(
                        f"{label}="
                        + status_path.read_text(encoding="utf-8", errors="replace")[-6000:]
                    )
                except OSError as snapshot_exc:
                    lines.append(f"{label}_unavailable={type(snapshot_exc).__name__}")
        for label, log_path in (
            ("initial_worker_log", first_log_path),
            ("replacement_worker_log", replacement_log_path),
        ):
            if log_path is not None:
                lines.append(f"{label}_tail={log_text(log_path)[-10000:]!r}")
        lines.append(
            "worker_processes="
            + repr({
                "initial": None if first is None else {
                    "pid": first.pid, "returncode": first.poll(),
                },
                "replacement": None if replacement is None else {
                    "pid": replacement.pid, "returncode": replacement.poll(),
                },
            })
        )
        return "\n".join(lines)

    try:
        phase = "initial_worker_launch_and_readiness"
        first, first_log, first_ready, first_log_path, first_stop, first_status_file = launch_worker("worker-before-crash")
        wait_until(
            lambda: first_ready.is_file() or first.poll() is not None,
            "initial worker readiness",
            seconds=45,
        )
        if not first_ready.is_file():
            pytest.fail(
                "Initial worker exited before readiness. " + log_text(first_log_path)[-6000:]
            )
        initial_ready = json.loads(first_ready.read_text(encoding="utf-8"))
        assert initial_ready["ready"] is True

        phase = "waiting_for_real_detached_dispatch"
        def dispatched_with_supervisor():
            attempt = read_attempt()
            metadata = attempt.metadata
            return (
                attempt.status == AttemptStatus.RUNNING
                and metadata.get("dispatch_state") == "started"
                and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                and metadata.get("harness_execution_id")
                and metadata.get("supervisor_endpoint_id")
                and metadata.get("supervisor_pid")
            )

        try:
            wait_until(
                dispatched_with_supervisor,
                "real detached harness dispatch",
                seconds=90,
            )
        except AssertionError as exc:
            attempt = read_attempt()
            try:
                worker_status = json.loads(first_status_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                worker_status = None
            pytest.fail(
                f"{exc} Worker process poll={first.poll()}; "
                f"attempt_status={attempt.status.value}; "
                f"attempt_metadata={attempt.metadata!r}; "
                f"worker_health={worker_status!r}; "
                f"worker_log={log_text(first_log_path)[-12000:]}"
            )
        phase = "waiting_for_durable_pre_restart_output"
        initial_attempt = read_attempt()
        original_execution_id = initial_attempt.metadata["harness_execution_id"]
        output_store = PostgresSupervisorOutputStore(live_database, original_execution_id)

        # Hermes emits substantial incremental text, while OMP can first
        # persist a short status/output frame ("Working...") before its final
        # response. Require a pre-marker durable frame for both, but do not
        # impose Hermes' larger text threshold on OMP.
        minimum_pre_restart_output_bytes = 1 if harness_id == "omp" else 256

        def has_live_output():
            current = read_attempt()
            try:
                payload = output_store.output_bytes()
            except Exception:
                return False
            if current.status != AttemptStatus.RUNNING:
                if marker.encode("utf-8") in payload:
                    raise AssertionError(
                        "Harness completed before the worker-crash window; "
                        "its marker is already in durable output, so restart "
                        "reattachment was not exercised."
                    )
                return False
            return (
                len(payload) >= minimum_pre_restart_output_bytes
                and marker.encode("utf-8") not in payload
            )

        try:
            wait_until(
                has_live_output,
                "at least one durable redacted output batch",
                seconds=first_output_timeout_seconds,
            )
        except AssertionError as exc:
            current_attempt = read_attempt()
            try:
                worker_status = json.loads(
                    first_status_file.read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                worker_status = None
            captured_output = output_store.output_bytes()
            pytest.fail(
                f"{exc} attempt_status={current_attempt.status.value}; "
                f"attempt_metadata={current_attempt.metadata!r}; "
                f"durable_output_bytes={len(captured_output)}; "
                f"worker_health={worker_status!r}; "
                f"worker_log={log_text(first_log_path)[-12000:]}"
            )
        pre_restart_output = output_store.output_bytes()
        assert pre_restart_output, "No output was durably captured before worker termination."

        phase = "terminating_initial_worker_and_waiting_for_lease_expiry"
        # TerminateProcess simulates an ungraceful worker crash. The supervisor
        # is a separate process and must remain alive under its own lifetime.
        first.kill()
        first.wait(timeout=20)
        first_log.close()
        first_log = None

        def lease_expired():
            with live_database.connect(purpose="worker.recovery") as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"""SELECT expires_at <= clock_timestamp()
                            FROM "{live_database.settings.schema}".frank_worker_leases
                            WHERE task_id=%s""",
                        (task_id,),
                    )
                    row = cursor.fetchone()
            return row is not None and row[0] is True

        wait_until(lease_expired, "crashed worker lease expiry", seconds=45)

        phase = "replacement_worker_startup_and_live_reattachment"
        replacement, replacement_log, replacement_ready, replacement_log_path, replacement_stop, replacement_status_file = (
            launch_worker("replacement-worker")
        )
        wait_until(
            lambda: replacement_ready.is_file() or replacement.poll() is not None,
            "replacement worker startup recovery",
            seconds=60,
        )
        if not replacement_ready.is_file():
            pytest.fail(
                "Replacement worker exited before readiness. "
                + log_text(replacement_log_path)[-8000:]
            )
        recovered_snapshot = json.loads(
            replacement_ready.read_text(encoding="utf-8")
        )
        assert recovered_snapshot["ready"] is True
        assert recovered_snapshot["recovered"] == 1
        assert recovered_snapshot["active_execution_count"] == 1

        phase = "waiting_for_task_finalization_and_durable_terminal_ack"
        repository = PostgresTaskRepository(live_database)

        def acceptance_finalized():
            attempt = read_attempt()
            task = repository.get_task(task_id)
            if (
                attempt.status not in {
                    AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
                    AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
                }
                or task.status not in {
                    TaskStatus.COMPLETED, TaskStatus.FAILED,
                    TaskStatus.CANCELLED,
                }
            ):
                return False
            with live_database.connect(purpose="supervisor.terminal_ack") as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"""SELECT state
                            FROM "{live_database.settings.schema}".frank_supervisor_terminal_ack_outbox
                            WHERE execution_id=%s""",
                        (original_execution_id,),
                    )
                    ack = cursor.fetchone()
            return ack is not None and ack[0] == "acknowledged"

        try:
            wait_until(
                acceptance_finalized,
                "task finalization and durable supervisor acknowledgement",
                seconds=min(timeout_seconds, 300),
            )
        except AssertionError as exc:
            try:
                worker_status = json.loads(
                    replacement_status_file.read_text(encoding="utf-8")
                )
            except (OSError, ValueError):
                worker_status = None
            current_attempt = read_attempt()
            current_task = repository.get_task(task_id)
            captured_output = output_store.output_bytes()
            output_tail = captured_output[-512:].decode(
                "utf-8", errors="replace",
            ).replace("\r", " ").replace("\n", " ")
            pytest.fail(
                f"{exc} attempt_status={current_attempt.status.value}; "
                f"task_status={current_task.status.value}; "
                f"attempt_metadata={current_attempt.metadata!r}; "
                f"durable_output_bytes={len(captured_output)}; "
                f"durable_output_tail={output_tail!r}; "
                f"worker_health={worker_status!r}; "
                f"worker_log={log_text(replacement_log_path)[-12000:]}"
            )
        phase = "verifying_final_identity_output_and_ack_invariants"
        final_attempt = read_attempt()
        task = repository.get_task(task_id)
        persisted = repository.get_execution_result(task_id, attempt_id)

        assert task.status == TaskStatus.COMPLETED
        assert final_attempt.status == AttemptStatus.SUCCEEDED
        assert final_attempt.metadata["harness_execution_id"] == original_execution_id
        for identity_key in (
            "supervisor_pid", "supervisor_endpoint_id", "supervisor_root_id",
        ):
            assert (
                final_attempt.metadata[identity_key]
                == initial_attempt.metadata[identity_key]
            ), f"Replacement worker must remain attached to the same supervisor ({identity_key})."
        assert len(repository.get_attempts(task_id)) == 1, (
            "Recovery must continue the original attempt, never redispatch a new attempt."
        )
        assert persisted is not None and marker in persisted.output
        final_output = output_store.output_bytes()
        assert final_output.startswith(pre_restart_output), (
            "Durable output after reattachment must preserve the pre-crash byte prefix."
        )
        batches = output_store.load()
        assert batches and all(
            left.through_sequence < right.through_sequence
            for left, right in zip(batches, batches[1:])
        )

        with live_database.connect(purpose="supervisor.terminal_ack") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT state FROM "{live_database.settings.schema}".frank_supervisor_terminal_ack_outbox
                        WHERE execution_id=%s""",
                    (original_execution_id,),
                )
                ack = cursor.fetchone()
        assert ack is not None and ack[0] == "acknowledged"
    except BaseException as exc:
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        pytest.fail(failure_report(exc), pytrace=False)
    finally:
        # Ask any surviving worker to stop claiming and drain its attached
        # execution before resorting to process termination. The deliberately
        # crashed first worker is already gone on the successful path.
        for process, stop_file in (
            (first, first_stop),
            (replacement, replacement_stop),
        ):
            if process is not None and process.poll() is None:
                if stop_file is not None:
                    stop_file.write_text("stop", encoding="ascii")
                try:
                    process.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    # The detached supervisor is independent and continues
                    # its bounded harness run; only this isolated worker is
                    # terminated as a final cleanup fallback.
                    process.kill()
                    process.wait(timeout=20)
        for stream in (first_log, replacement_log):
            if stream is not None and not stream.closed:
                stream.close()

