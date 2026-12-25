from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from uuid import UUID
from contextlib import contextmanager
import json
import pytest
from core.orchestrator.workers import WorkerCoordinator

TASK_ID = "c88d4d4a-6547-4391-a269-6323232fef60"
ATTEMPT_ID = "7658614f-d4b8-43c4-b59c-900c7e4ddd22"

class FakeCursor:
    def __init__(self, candidate):
        self.candidate = candidate
        self.calls = []
        self.results = []
        self.rowcount = 0

    def execute(self, query, params=None):
        self.calls.append((query, params))
        normalized = " ".join(query.split())
        self.rowcount = 0

        if "JOIN" in normalized and "frank_execution_attempts" in normalized:
            candidate = self.candidate
            if candidate is not None and len(params or ()) >= 2:
                target_a, target_b = params[-2:]
                if target_a is not None or target_b is not None:
                    if (
                        target_a is None
                        or target_b is None
                        or str(candidate[0]) != str(target_a)
                        or str(candidate[0]) != str(target_b)
                    ):
                        candidate = None

            if candidate is not None:
                status = str(candidate[3])
                metadata = candidate[4]
                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                if status in terminal_statuses and (
                    not metadata.get("last_reconciled_at")
                    or metadata.get("last_native_status") != status
                ):
                    candidate = None

            self.results.append((candidate[0],) if candidate is not None else None)

        elif "SELECT status, current_attempt_id, version" in normalized and "FOR UPDATE" in normalized:
            candidate = self.candidate
            self.results.append(
                (candidate[2], candidate[1], candidate[5])
                if candidate is not None else None
            )

        elif "SELECT id, status, metadata" in normalized:
            candidate = self.candidate
            self.results.append(
                (candidate[1], candidate[3], candidate[4], candidate[6] if len(candidate) > 6 else "codex")
                if candidate is not None else None
            )

        elif "SELECT worker_id, expires_at > clock_timestamp()" in normalized:
            self.results.append(("previous-worker", False))

        elif (
            normalized.startswith("INSERT INTO")
            and "RETURNING leased_at, heartbeat_at, expires_at" in normalized
        ):
            now = datetime.now(timezone.utc)
            self.results.append((now, now, now + timedelta(seconds=60)))

        elif "RETURNING version" in normalized:
            self.results.append((11,))

        elif "MAX(sequence)" in normalized:
            self.results.append((5,))

        elif normalized.startswith("DELETE FROM"):
            self.rowcount = 1

        else:
            self.rowcount = 1

    def fetchone(self):
        return self.results.pop(0) if self.results else None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False
class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor
    def cursor(self):
        return self._cursor
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False

class FakeDatabase:
    def __init__(self, cursor):
        self.settings = SimpleNamespace(schema="public")
        self.connection = FakeConnection(cursor)
        self.purposes = []
    @contextmanager
    def connect(self, *, purpose):
        self.purposes.append(purpose)
        yield self.connection

def build(status="succeeded", *, harness_id="codex", metadata=None):
    metadata = dict(metadata or {
        "dispatch_state": "started",
        "harness_execution_id": "b38cbbba-81f2-4ec1-b3f7-198d3703dd20",
        "native_process_id": "25568",
        "native_manifest_path": "C:/execution/manifest.json",
        "native_session_id": "test-session",
        "last_reconciled_at": "2026-12-17T18:12:56Z",
        "last_native_status": status,
        "recovery_blocked": True,
        "native_exit_confirmed": False,
        "native_recovery_enabled": True,
    })
    candidate = (UUID(TASK_ID), UUID(ATTEMPT_ID), "executing", status, metadata, 1, harness_id)
    cursor = FakeCursor(candidate)
    database = FakeDatabase(cursor)
    return WorkerCoordinator(database), cursor, database

@pytest.mark.parametrize("status", ["succeeded", "failed", "cancelled", "interrupted"])
def test_reclaims_reconciled_terminal_attempt(status):
    coordinator, cursor, database = build(status)
    lease = coordinator.claim_recoverable_task("m27.4-terminal-recovery", lease_seconds=60)
    assert lease is not None
    assert lease.task_id == UUID(TASK_ID)
    assert lease.expires_at > datetime.now(timezone.utc)
    assert database.purposes == ["worker.recovery"]
    event_calls = [params for query, params in cursor.calls if "INSERT INTO" in query and "frank_task_events" in query]
    assert len(event_calls) == 1
    assert event_calls[0][3] == "worker.terminal_execution_reclaimed"
    payload = json.loads(event_calls[0][7])
    assert payload["terminal_reconciliation"] is True
    assert payload["new_dispatch"] is False
    assert payload["attempt_status"] == status
    assert payload["native_exit_confirmed"] is False


@pytest.mark.parametrize("harness_id", ["hermes", "omp"])
def test_claims_only_running_detached_supervisor_identity(harness_id):
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": "b38cbbba-81f2-4ec1-b3f7-198d3703dd20",
        "native_recovery_enabled": True,
        "native_root_id": "trusted-root",
        "native_endpoint_id": "a" * 32,
        "native_process_id": "12345",
        "native_manifest_path": "C:/execution/manifest.json",
    }
    if harness_id == "omp":
        metadata["native_session_id"] = "22222222-2222-4222-8222-222222222222"
        metadata["native_session_id_required"] = True
    coordinator, cursor, _ = build(
        "running", harness_id=harness_id, metadata=metadata,
    )

    lease = coordinator.claim_recoverable_task("detached-recovery-worker")

    assert lease is not None
    assert lease.task_id == UUID(TASK_ID)
    claim_query = cursor.calls[0][0]
    assert "native_recovery_enabled" in claim_query
    assert "native_manifest_path" in claim_query
    assert "native_process_id" in claim_query


def test_process_local_hermes_is_not_claimed_as_detached_supervisor():
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": "b38cbbba-81f2-4ec1-b3f7-198d3703dd20",
        "native_process_id": "25568",
        "native_manifest_path": "C:/execution/manifest.json",
        "native_session_id": "test-session",
    }
    coordinator, cursor, _ = build(
        "running", harness_id="hermes", metadata=metadata,
    )

    assert coordinator.claim_recoverable_task("detached-recovery-worker") is None


def test_detached_omp_requires_persisted_native_session_identity():
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": "b38cbbba-81f2-4ec1-b3f7-198d3703dd20",
        "native_dispatch_mode": "detached_windows_supervisor",
        "native_root_id": "trusted-root",
        "native_endpoint_id": "a" * 32,
        "native_process_id": "12345",
        "native_session_id_required": True,
    }
    coordinator, cursor, _ = build(
        "running", harness_id="omp", metadata=metadata,
    )

    assert coordinator.claim_recoverable_task("detached-recovery-worker") is None

def test_query_excludes_active_leases_and_pending_controls():
    coordinator, cursor, _ = build()
    coordinator.claim_recoverable_task("recovery-test-worker")
    query = cursor.calls[0][0]
    assert "expires_at > clock_timestamp()" in query
    assert "frank_task_controls" in query
    assert "last_reconciled_at" in query

def test_no_candidate_performs_no_claim_or_audit_write():
    coordinator, cursor, _ = build()
    cursor.candidate = None
    assert coordinator.claim_recoverable_task("recovery-test-worker") is None
    assert len(cursor.calls) == 1

def test_contradictory_reconciliation_metadata_is_rejected():
    coordinator, cursor, _ = build()
    cursor.candidate = (
        UUID(TASK_ID), UUID(ATTEMPT_ID), "executing", "succeeded",
        {"last_reconciled_at": "2026-12-17T18:12:56Z", "last_native_status": "failed"},
        1,
    )
    assert coordinator.claim_recoverable_task("recovery-test-worker") is None
    assert len(cursor.calls) == 1


def test_targeted_claim_filters_to_requested_task():
    coordinator, cursor, _ = build()

    lease = coordinator.claim_recoverable_task(
        "m27.4-targeted-recovery",
        task_id=TASK_ID,
    )

    assert lease is not None
    assert lease.task_id == UUID(TASK_ID)

    query, params = cursor.calls[0]
    assert "(%s::uuid IS NULL OR t.id = %s)" in query
    assert params[-2:] == (TASK_ID, TASK_ID)


def test_targeted_claim_does_not_claim_a_different_task():
    coordinator, cursor, _ = build()
    other_task_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

    cursor.candidate = (
        UUID(other_task_id),
        UUID(ATTEMPT_ID),
        "executing",
        "succeeded",
        build()[1].candidate[4],
        1,
    )

    lease = coordinator.claim_recoverable_task(
        "m27.4-targeted-recovery",
        task_id=TASK_ID,
    )

    assert lease is None
    assert len(cursor.calls) == 1


def test_invalid_target_task_id_is_rejected_before_database_access():
    coordinator, cursor, database = build()

    with pytest.raises(ValueError):
        coordinator.claim_recoverable_task(
            "m27.4-targeted-recovery",
            task_id="not-a-uuid",
        )

    assert cursor.calls == []
    assert database.purposes == []


def test_generic_recovery_claim_remains_supported():
    coordinator, cursor, _ = build()

    lease = coordinator.claim_recoverable_task(
        "m27.4-generic-recovery",
    )

    assert lease is not None
    assert cursor.calls[0][1][-2:] == (None, None)
