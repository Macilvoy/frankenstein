
import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from core.orchestrator.controls import TaskControlService, TaskControlError
from core.orchestrator.models import TaskStatus
from core.orchestrator.repositories import (
    PostgresTaskRepository,
    RepositoryError,
    ConcurrentTaskUpdateError,
    TaskNotFoundError,
)
from core.orchestrator.workers import (
    WorkerCoordinator,
    WorkerLease,
    WorkerCoordinationError,
)


MISSING = object()

TASK = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
ATTEMPT = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
WORKER = "worker-test"
TOKEN = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
NOW = datetime.now(timezone.utc)
FUTURE = NOW + timedelta(minutes=5)
PAST = NOW - timedelta(minutes=5)


class Cursor:
    def __init__(self, responses=(), rowcount=1):
        self.responses = list(responses)
        self.rowcount = rowcount
        self.calls = []
        self.insert_params = []
        self.update_params = []
        self.delete_params = []

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        self.calls.append((normalized, params))
        if normalized.startswith("INSERT INTO"):
            self.insert_params.append((normalized, params))
        if normalized.startswith("UPDATE"):
            self.update_params.append((normalized, params))
        if normalized.startswith("DELETE FROM"):
            self.delete_params.append((normalized, params))

    def fetchone(self):
        if not self.responses:
            raise AssertionError("Unexpected fetchone() call")
        return self.responses.pop(0)

    def fetchall(self):
        if not self.responses:
            return []
        result = self.responses.pop(0)
        return result


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return CursorContext(self._cursor)


class CursorContext:
    def __init__(self, cursor):
        self.cursor_value = cursor

    def __enter__(self):
        return self.cursor_value

    def __exit__(self, *args):
        return False


class Database:
    def __init__(self, cursor):
        self.cursor_value = cursor
        self.purposes = []

    def connect(self, *, purpose):
        self.purposes.append(purpose)
        return Connection(self.cursor_value)


def build_service(cls, cursor):
    instance = cls.__new__(cls)
    instance.database = Database(cursor)
    instance._schema = '"public"'
    return instance


def lease(expiry=FUTURE, worker=WORKER, token=TOKEN):
    return WorkerLease(
        task_id=TASK,
        worker_id=worker,
        token=token,
        leased_at=NOW - timedelta(minutes=1),
        heartbeat_at=NOW,
        expires_at=expiry,
    )


def task_row(status="failed", version=7, attempt_count=1):
    return (
        str(TASK),
        {"request": "test task"},
        status,
        NOW - timedelta(hours=1),
        NOW - timedelta(minutes=1),
        version,
        None,
        attempt_count,
        str(ATTEMPT),
    )


# ---------------------------------------------------------------------------
# Task control acknowledgement
# ---------------------------------------------------------------------------

def control_cursor(
    *,
    task_status="executing",
    version=7,
    attempt_id=ATTEMPT,
    attempt_status="succeeded",
    lease_row=MISSING,
    control_exists=(1,),
    control_action=("pause",),
    update_count=1,
    control_delete_count=1,
    lease_delete_count=1,
):
    responses = [
        (task_status, version, str(attempt_id) if attempt_id else None),
        control_exists,
    ]
    if control_exists is not None:
        responses.extend([
            (attempt_status,),
            (WORKER, str(TOKEN), True) if lease_row is MISSING else lease_row,
            control_action,
        ])
        if control_action is not None:
            responses.append((1,))  # event sequence
    cursor = Cursor(responses, rowcount=update_count)
    cursor.control_delete_count = control_delete_count
    cursor.lease_delete_count = lease_delete_count
    return cursor


def test_pause_acknowledgement_retains_worker_lease():
    cursor = control_cursor(control_action=("pause",))
    service = build_service(TaskControlService, cursor)

    result = service.apply_worker_control(lease())

    assert result == TaskStatus.WAITING
    assert any("UPDATE" in sql for sql, _ in cursor.calls)
    assert any("DELETE FROM" in sql and "task_controls" in sql
               for sql, _ in cursor.calls)
    assert not any("DELETE FROM" in sql and "worker_leases" in sql
                   for sql, _ in cursor.calls)
    event = next(params for sql, params in cursor.insert_params
                 if "task_events" in sql)
    assert event[3] == "task.pause_acknowledged"
    payload = json.loads(event[7])
    assert payload["worker_acknowledged"] is True
    assert payload["attempt_status"] == "succeeded"


def test_cancel_acknowledgement_deletes_control_and_exact_lease():
    cursor = control_cursor(control_action=("cancel",))
    service = build_service(TaskControlService, cursor)

    result = service.apply_worker_control(lease())

    assert result == TaskStatus.CANCELLED
    lease_deletes = [
        (sql, params) for sql, params in cursor.delete_params
        if "worker_leases" in sql
    ]
    assert len(lease_deletes) == 1
    assert lease_deletes[0][1][:3] == (str(TASK), WORKER, str(TOKEN))
    assert "expires_at >" in lease_deletes[0][0]


@pytest.mark.parametrize("attempt_status", [
    "queued", "running", "unknown", None,
])
def test_control_refuses_nonterminal_or_missing_attempt(attempt_status):
    cursor = control_cursor(attempt_status=attempt_status)
    service = build_service(TaskControlService, cursor)

    with pytest.raises(TaskControlError):
        service.apply_worker_control(lease())

    assert not cursor.update_params
    assert not cursor.insert_params


def test_control_without_current_attempt_is_rejected():
    cursor = control_cursor(attempt_id=None)
    service = build_service(TaskControlService, cursor)

    with pytest.raises(TaskControlError, match="without a current"):
        service.apply_worker_control(lease())


def test_control_without_pending_request_returns_none():
    cursor = control_cursor(control_exists=None)
    service = build_service(TaskControlService, cursor)

    assert service.apply_worker_control(lease()) is None
    assert not cursor.update_params


@pytest.mark.parametrize("lease_row", [
    None,
    ("other-worker", str(TOKEN), True),
    (WORKER, str(UUID(int=123)), True),
    (WORKER, str(TOKEN), False),
])
def test_control_rejects_missing_or_invalid_lease(lease_row):
    cursor = control_cursor(lease_row=lease_row)
    service = build_service(TaskControlService, cursor)

    assert service.apply_worker_control(lease()) is None
    assert not cursor.update_params


def test_control_rejects_unknown_stored_action():
    cursor = control_cursor(control_action=("terminate",))
    service = build_service(TaskControlService, cursor)

    with pytest.raises(TaskControlError, match="invalid action"):
        service.apply_worker_control(lease())

    assert not cursor.update_params


def test_control_optimistic_update_failure_is_rejected():
    cursor = control_cursor(update_count=0)
    service = build_service(TaskControlService, cursor)

    with pytest.raises(TaskControlError, match="Concurrent task update"):
        service.apply_worker_control(lease())

    assert not cursor.insert_params


# ---------------------------------------------------------------------------
# Repository retry scheduling
# ---------------------------------------------------------------------------

def retry_cursor(
    *,
    task=None,
    attempt=(1, "failed", "provider_error"),
    maximum=(1,),
    lease_row=None,
    control_row=None,
    sequence=(3,),
    update_count=1,
):
    if task is None:
        task = task_row()
    cursor = Cursor(
        [task, attempt, maximum, lease_row, control_row, sequence],
        rowcount=update_count,
    )
    return cursor


def schedule_retry(cursor, **kwargs):
    repository = build_service(PostgresTaskRepository, cursor)
    defaults = {
        "expected_version": 7,
        "available_at": FUTURE,
        "reason": "retry after transient failure",
        "actor": "test",
    }
    defaults.update(kwargs)
    return repository.schedule_retry(TASK, **defaults)


def test_retry_succeeds_and_emits_two_ordered_events():
    cursor = retry_cursor()
    result = schedule_retry(cursor)

    assert result.status == TaskStatus.READY
    assert result.version == 8
    assert result.attempt_count == 1
    assert result.current_attempt_id == str(ATTEMPT)

    events = [
        params for sql, params in cursor.insert_params
        if "task_events" in sql
    ]
    assert len(events) == 2
    assert events[0][2] == 3
    assert events[0][3] == "task.status_changed"
    assert events[1][2] == 4
    assert events[1][3] == "orchestration.retry_scheduled"

    payload = json.loads(events[1][7])
    assert payload["attempt_id"] == str(ATTEMPT)
    assert payload["attempt_number"] == 1
    assert payload["failure_category"] == "provider_error"
    assert payload["available_at"] == FUTURE.isoformat()


def test_retry_uses_persisted_metadata_over_caller_payload():
    cursor = retry_cursor()
    schedule_retry(
        cursor,
        payload={
            "attempt_id": "forged",
            "attempt_number": 999,
            "failure_category": "forged",
            "note": "safe",
        },
    )

    event = [
        params for sql, params in cursor.insert_params
        if "task_events" in sql
    ][1]
    payload = json.loads(event[7])
    assert payload["attempt_id"] == str(ATTEMPT)
    assert payload["attempt_number"] == 1
    assert payload["failure_category"] == "provider_error"
    assert payload["note"] == "safe"


@pytest.mark.parametrize("payload", [
    {"token": "secret"},
    {"nested": {"password": "secret"}},
    {"items": [{"private-key": "secret"}]},
    {"authorization": {"header": "secret"}},
])
def test_retry_rejects_sensitive_payload_recursively(payload):
    cursor = retry_cursor()
    with pytest.raises(ValueError, match="Sensitive data"):
        schedule_retry(cursor, payload=payload)
    assert not cursor.calls


@pytest.mark.parametrize("payload", [[], "not-a-mapping"])
def test_retry_rejects_non_mapping_payload(payload):
    cursor = retry_cursor()
    with pytest.raises(TypeError):
        schedule_retry(cursor, payload=payload)
    assert not cursor.calls


def test_retry_rejects_naive_datetime():
    cursor = retry_cursor()
    with pytest.raises(ValueError, match="timezone-aware"):
        schedule_retry(cursor, available_at=datetime.now())
    assert not cursor.calls


def test_retry_rejects_missing_task():
    cursor = retry_cursor(task=None)
    cursor.responses[0] = None
    with pytest.raises(TaskNotFoundError):
        schedule_retry(cursor)
    assert not cursor.update_params


def test_retry_rejects_stale_task_version():
    row = list(task_row())
    row[5] = 8
    cursor = retry_cursor(task=tuple(row))

    with pytest.raises(ConcurrentTaskUpdateError):
        schedule_retry(cursor)

    assert not cursor.update_params


def test_retry_rejects_non_failed_task():
    row = list(task_row())
    row[2] = "executing"
    cursor = retry_cursor(task=tuple(row))

    with pytest.raises(RepositoryError, match="Only failed"):
        schedule_retry(cursor)

    assert not cursor.update_params


@pytest.mark.parametrize("attempt", [
    None,
    ("1", "running", "provider_error"),
    ("2", "failed", "provider_error"),
])
def test_retry_rejects_missing_or_inconsistent_attempt(attempt):
    cursor = retry_cursor(attempt=attempt)

    with pytest.raises(RepositoryError):
        schedule_retry(cursor)

    assert not cursor.update_params


def test_retry_rejects_inconsistent_attempt_history():
    cursor = retry_cursor(maximum=(2,))

    with pytest.raises(RepositoryError):
        schedule_retry(cursor)

    assert not cursor.update_params


def test_retry_refuses_even_expired_unreconciled_lease():
    cursor = retry_cursor(lease_row=(1,))

    with pytest.raises(RepositoryError, match="lease still exists"):
        schedule_retry(cursor)

    assert not cursor.update_params


def test_retry_refuses_pending_control():
    cursor = retry_cursor(control_row=(1,))

    with pytest.raises(RepositoryError, match="pending task control"):
        schedule_retry(cursor)

    assert not cursor.update_params


def test_retry_rejects_failed_task_without_current_attempt():
    row = list(task_row())
    row[8] = None
    cursor = retry_cursor(task=tuple(row))

    with pytest.raises(RepositoryError, match="no persisted current attempt"):
        schedule_retry(cursor)

    assert not cursor.update_params


def test_retry_rejects_task_update_race():
    cursor = retry_cursor(update_count=0)

    with pytest.raises(ConcurrentTaskUpdateError):
        schedule_retry(cursor)

    assert not cursor.insert_params


# ---------------------------------------------------------------------------
# Worker finalization
# ---------------------------------------------------------------------------

def finalize_cursor(
    *,
    task_status="executing",
    version=7,
    current_attempt=ATTEMPT,
    attempt_status="succeeded",
    lease_row=MISSING,
    pending_control=None,
    update_count=1,
    delete_count=1,
):
    responses = [
        (
            task_status,
            version,
            str(current_attempt) if current_attempt else None,
        ),
        (attempt_status,),
        (WORKER, str(TOKEN), True, datetime.now(timezone.utc)) if lease_row is MISSING else lease_row,
        pending_control,
        (4,),
    ]
    cursor = Cursor(responses, rowcount=update_count)
    cursor.delete_count = delete_count
    return cursor


def finalize(cursor, attempt_id=ATTEMPT):
    coordinator = build_service(WorkerCoordinator, cursor)
    return coordinator.finalize_execution(lease(), str(attempt_id))


@pytest.mark.parametrize("attempt_status,expected", [
    ("succeeded", TaskStatus.COMPLETED),
    ("failed", TaskStatus.FAILED),
    ("interrupted", TaskStatus.FAILED),
    ("cancelled", TaskStatus.CANCELLED),
])
def test_finalize_maps_terminal_attempt_to_task_status(attempt_status, expected):
    cursor = finalize_cursor(attempt_status=attempt_status)

    result = finalize(cursor)

    assert result == expected
    assert len(cursor.update_params) == 1
    assert len(cursor.insert_params) == 1
    assert len(cursor.delete_params) == 1

    event = cursor.insert_params[0][1]
    assert event[3] == "task.execution_finalized"
    payload = json.loads(event[7])
    assert payload["attempt_id"] == str(ATTEMPT)
    assert payload["attempt_status"] == attempt_status
    assert payload["lease_released"] is True


@pytest.mark.parametrize("attempt_status", [
    "queued", "running", "unknown", None,
])
def test_finalize_rejects_nonterminal_attempt(attempt_status):
    cursor = finalize_cursor(attempt_status=attempt_status)

    with pytest.raises(WorkerCoordinationError, match="terminal state"):
        finalize(cursor)

    assert not cursor.update_params
    assert not cursor.insert_params
    assert not cursor.delete_params


def test_finalize_rejects_nonexecuting_task():
    cursor = finalize_cursor(task_status="waiting")

    with pytest.raises(WorkerCoordinationError, match="not executing"):
        finalize(cursor)

    assert not cursor.update_params


def test_finalize_rejects_noncurrent_attempt():
    cursor = finalize_cursor(current_attempt=UUID(int=123))

    with pytest.raises(WorkerCoordinationError, match="current attempt"):
        finalize(cursor)

    assert not cursor.update_params


@pytest.mark.parametrize("lease_row", [
    None,
    ("other-worker", str(TOKEN), True),
    (WORKER, str(UUID(int=123)), True),
    (WORKER, str(TOKEN), False),
])
def test_finalize_rejects_invalid_lease(lease_row):
    cursor = finalize_cursor(lease_row=lease_row)

    with pytest.raises(WorkerCoordinationError, match="unexpired task lease"):
        finalize(cursor)

    assert not cursor.update_params
    assert not cursor.insert_params
    assert not cursor.delete_params


def test_finalize_refuses_pending_control():
    cursor = finalize_cursor(pending_control=(1,))

    with pytest.raises(WorkerCoordinationError, match="control is pending"):
        finalize(cursor)

    assert not cursor.update_params
    assert not cursor.insert_params
    assert not cursor.delete_params


def test_finalize_rejects_optimistic_update_race():
    cursor = finalize_cursor(update_count=0)

    with pytest.raises(WorkerCoordinationError, match="changed during finalization"):
        finalize(cursor)

    assert not cursor.insert_params
    assert not cursor.delete_params


def test_finalize_rejects_missing_task():
    cursor = finalize_cursor()
    cursor.responses[0] = None

    with pytest.raises(WorkerCoordinationError, match="Task not found"):
        finalize(cursor)


def test_finalize_rejects_missing_attempt():
    cursor = finalize_cursor()
    cursor.responses[1] = None

    with pytest.raises(WorkerCoordinationError, match="Attempt not found"):
        finalize(cursor)

    assert not cursor.update_params


def test_finalize_uses_exact_lease_identity_for_release():
    cursor = finalize_cursor()
    finalize(cursor)

    sql, params = cursor.delete_params[0]
    assert "worker_id = %s" in sql
    assert "lease_token = %s" in sql
    assert params == (str(TASK), WORKER, str(TOKEN))

# ---------------------------------------------------------------------------
# PostgreSQL wall-clock semantics for worker lease lifecycle
# ---------------------------------------------------------------------------

def test_worker_lease_lifecycle_uses_database_wall_clock():
    claim_cursor = Cursor([
        (str(TASK), TaskStatus.READY.value),
        (NOW, NOW, FUTURE),
        (8,),
        (5,),
    ])
    coordinator = build_service(WorkerCoordinator, claim_cursor)
    coordinator.claim_ready_task(WORKER)
    claim_sql = chr(10).join(sql for sql, _ in claim_cursor.calls)
    assert "clock_timestamp()" in claim_sql
    assert "CURRENT_TIMESTAMP" not in claim_sql

    heartbeat_cursor = Cursor([(NOW, NOW, FUTURE)])
    coordinator = build_service(WorkerCoordinator, heartbeat_cursor)
    coordinator.heartbeat(lease())
    heartbeat_sql = chr(10).join(sql for sql, _ in heartbeat_cursor.calls)
    assert "clock_timestamp()" in heartbeat_sql
    assert "CURRENT_TIMESTAMP" not in heartbeat_sql

    release_cursor = Cursor([("ready",)])
    coordinator = build_service(WorkerCoordinator, release_cursor)
    assert coordinator.release(lease()) is True
    release_sql = chr(10).join(sql for sql, _ in release_cursor.calls)
    assert "clock_timestamp()" in release_sql
    assert "CURRENT_TIMESTAMP" not in release_sql

    final_cursor = finalize_cursor()
    finalize(final_cursor)
    final_sql = chr(10).join(sql for sql, _ in final_cursor.calls)
    assert "clock_timestamp()" in final_sql
    assert "CURRENT_TIMESTAMP" not in final_sql


def test_expired_lease_recovery_uses_database_wall_clock():
    cursor = Cursor([[]])
    coordinator = build_service(WorkerCoordinator, cursor)
    assert coordinator.recover_expired_leases() == ()
    sql = chr(10).join(statement for statement, _ in cursor.calls)
    assert "clock_timestamp()" in sql
    assert "CURRENT_TIMESTAMP" not in sql
