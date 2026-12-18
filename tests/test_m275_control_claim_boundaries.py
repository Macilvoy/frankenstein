import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

import pytest

from core.orchestrator.controls import TaskControlService, TaskControlError
from core.orchestrator.workers import (
    WorkerCoordinator,
    WorkerCoordinationError,
    LeaseLostError,
)


TASK = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
TOKEN = UUID("cccccccc-cccc-4ccc-8ccc-cccccccccccc")
NOW = datetime.now(timezone.utc)
OLD = NOW - timedelta(minutes=2)
FUTURE = NOW + timedelta(minutes=5)


class ScriptedCursor:
    def __init__(self, responses=(), *, rowcount=1):
        self.responses = list(responses)
        self.rowcount = rowcount
        self.calls = []
        self.insert_params = []
        self.update_params = []
        self.delete_params = []
        self.last_sql = ""

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        normalized = " ".join(sql.split())
        self.last_sql = normalized

        if "RETURNING requested_at" in normalized:
            self.responses.insert(0, (NOW,))

        if (
            normalized.startswith("INSERT INTO")
            and "RETURNING leased_at, heartbeat_at, expires_at" in normalized
        ):
            self.responses.insert(0, (OLD, NOW, NOW + timedelta(seconds=90)))

        self.calls.append((normalized, params))

        if normalized.startswith("INSERT INTO"):
            self.insert_params.append((normalized, params))
        elif normalized.startswith("UPDATE"):
            self.update_params.append((normalized, params))
        elif normalized.startswith("DELETE FROM"):
            self.delete_params.append((normalized, params))

    def fetchone(self):
        if not self.responses:
            raise AssertionError(
                f"Unexpected fetchone() after SQL: {self.last_sql}"
            )
        return self.responses.pop(0)

    def fetchall(self):
        if not self.responses:
            return []
        return self.responses.pop(0)


class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


class FakeDatabase:
    def __init__(self, cursor):
        self.cursor_value = cursor
        self.purposes = []

    def connect(self, *, purpose):
        self.purposes.append(purpose)
        return FakeConnection(self.cursor_value)


def make_service(cls, cursor):
    instance = cls.__new__(cls)
    instance.database = FakeDatabase(cursor)
    instance._schema = '"public"'
    return instance


def control_service(cursor):
    return make_service(TaskControlService, cursor)


def worker_service(cursor):
    return make_service(WorkerCoordinator, cursor)


def lease():
    from core.orchestrator.workers import WorkerLease
    return WorkerLease(
        task_id=TASK,
        worker_id="worker-a",
        token=TOKEN,
        leased_at=OLD,
        heartbeat_at=NOW,
        expires_at=FUTURE,
    )


# ---------------------------------------------------------------------------
# TaskControlService.request
# ---------------------------------------------------------------------------

def test_request_creates_pause_and_audit_event():
    cursor = ScriptedCursor([
        ("executing",),
        (str(TOKEN),),
        None,
        (1,),
    ])
    service = control_service(cursor)

    result = service.request(TASK, "pause", requested_by="operator")

    assert result.task_id == TASK
    assert result.action == "pause"
    assert result.requested_by == "operator"
    assert len(cursor.insert_params) == 2

    control_insert = next(
        params for sql, params in cursor.insert_params
        if "task_controls" in sql
    )
    assert control_insert[0:3] == (str(TASK), "pause", "operator")

    event = next(
        params for sql, params in cursor.insert_params
        if "task_events" in sql
    )
    assert event[3] == "task.pause_requested"
    assert json.loads(event[7]) == {
        "control": "pause",
        "effective_control": "pause",
    }


def test_request_upgrades_pause_to_cancel():
    cursor = ScriptedCursor([
        ("executing",),
        (str(TOKEN),),
        ("pause", "first-operator", OLD),
        (1,),
    ])
    service = control_service(cursor)

    result = service.request(TASK, "cancel", requested_by="second-operator")

    assert result.action == "cancel"
    assert result.requested_by == "second-operator"
    assert len(cursor.update_params) == 1
    assert not any("INSERT INTO" in sql and "task_controls" in sql
                   for sql, _ in cursor.insert_params)


def test_request_does_not_downgrade_existing_cancel():
    cursor = ScriptedCursor([
        ("executing",),
        (str(TOKEN),),
        ("cancel", "original-operator", OLD),
        (1,),
    ])
    service = control_service(cursor)

    result = service.request(TASK, "pause", requested_by="later-operator")

    assert result.action == "cancel"
    assert result.requested_by == "original-operator"
    assert result.requested_at == OLD
    assert not cursor.update_params


def test_repeated_cancel_preserves_original_request():
    cursor = ScriptedCursor([
        ("executing",),
        (str(TOKEN),),
        ("cancel", "original-operator", OLD),
        (1,),
    ])
    result = control_service(cursor).request(
        TASK, "cancel", requested_by="later-operator"
    )

    assert result.action == "cancel"
    assert result.requested_by == "original-operator"
    assert result.requested_at == OLD
    assert not cursor.update_params


@pytest.mark.parametrize("action", ["terminate", "", None])
def test_request_rejects_unsupported_action(action):
    cursor = ScriptedCursor()
    with pytest.raises(ValueError, match="pause or cancel"):
        control_service(cursor).request(TASK, action)
    assert not cursor.calls


@pytest.mark.parametrize(
    "actor",
    ["", "   ", "bad\nactor", "x" * 129, None],
)
def test_request_rejects_invalid_actor_before_database_access(actor):
    cursor = ScriptedCursor()
    with pytest.raises(ValueError, match="actor"):
        control_service(cursor).request(TASK, "pause", requested_by=actor)
    assert not cursor.calls


@pytest.mark.parametrize(
    "responses",
    [
        [None],
        [("waiting",)],
        [("executing",), None],
    ],
)
def test_request_rejects_missing_task_wrong_status_or_missing_lease(responses):
    cursor = ScriptedCursor(responses)
    with pytest.raises(TaskControlError):
        control_service(cursor).request(TASK, "pause")


# ---------------------------------------------------------------------------
# TaskControlService.get_pending_control
# ---------------------------------------------------------------------------

def test_get_pending_control_returns_control_for_exact_active_lease():
    cursor = ScriptedCursor([
        ("pause", "operator", OLD),
    ])
    service = control_service(cursor)

    result = service.get_pending_control(lease())

    assert result.task_id == TASK
    assert result.action == "pause"
    assert result.requested_by == "operator"

    sql, params = cursor.calls[0]
    assert "l.worker_id = %s" in sql
    assert "l.lease_token = %s" in sql
    assert "l.expires_at > CURRENT_TIMESTAMP" in sql
    assert params[:3] == (str(TASK), "worker-a", str(TOKEN))


def test_get_pending_control_returns_none_when_no_exact_active_match():
    cursor = ScriptedCursor([None])
    result = control_service(cursor).get_pending_control(lease())
    assert result is None


# ---------------------------------------------------------------------------
# TaskControlService.resume
# ---------------------------------------------------------------------------

def test_resume_restores_execution_and_retains_original_lease():
    cursor = ScriptedCursor([
        ("waiting", 9),
        (1,),
        None,
        (1,),
    ])
    service = control_service(cursor)

    assert service.resume(TASK, resumed_by="operator") is None

    assert len(cursor.update_params) == 1
    update_sql, update_params = cursor.update_params[0]
    assert "version = version + 1" in update_sql
    assert update_params[0] == "executing"
    assert update_params[1:] == (str(TASK), 9)

    assert not cursor.delete_params

    event = next(
        params for sql, params in cursor.insert_params
        if "task_events" in sql
    )
    assert event[3] == "task.resumed"
    assert json.loads(event[7]) == {"original_worker_retained": True}


@pytest.mark.parametrize(
    "responses",
    [
        [None],
        [("executing", 9)],
        [("waiting", 9), None],
        [("waiting", 9), (1,), ("pause",)],
    ],
)
def test_resume_rejects_missing_task_wrong_status_expired_lease_or_pending_control(
    responses,
):
    cursor = ScriptedCursor(responses)
    with pytest.raises(TaskControlError):
        control_service(cursor).resume(TASK)

    assert not cursor.update_params


def test_resume_rejects_optimistic_update_race():
    cursor = ScriptedCursor([
        ("waiting", 9),
        (1,),
        None,
    ], rowcount=0)

    with pytest.raises(TaskControlError, match="Concurrent task update"):
        control_service(cursor).resume(TASK)

    assert len(cursor.update_params) == 1
    assert not cursor.insert_params


# ---------------------------------------------------------------------------
# WorkerCoordinator.claim_ready_task
# ---------------------------------------------------------------------------

def test_claim_ready_task_returns_lease_and_records_claim_event():
    cursor = ScriptedCursor([
        (str(TASK), "ready"),
        (12,),
        (4,),
    ])
    service = worker_service(cursor)

    result = service.claim_ready_task("worker-a", lease_seconds=90)

    assert result.task_id == TASK
    assert result.worker_id == "worker-a"
    assert isinstance(result.token, UUID)
    assert result.expires_at > result.leased_at

    assert len(cursor.insert_params) == 2
    lease_insert = next(
        params for sql, params in cursor.insert_params
        if "worker_leases" in sql
    )
    assert lease_insert[0:2] == (str(TASK), "worker-a")
    assert lease_insert[2] == str(result.token)

    event = next(
        params for sql, params in cursor.insert_params
        if "task_events" in sql
    )
    assert event[2] == 4
    assert event[3] == "worker.task_claimed"
    assert event[4] == "worker-a"
    assert json.loads(event[7]) == {"lease_created": True}

    select_sql = cursor.calls[0][0]
    assert "ORDER BY created_at ASC, id ASC" in select_sql
    assert "FOR UPDATE SKIP LOCKED" in select_sql


def test_claim_ready_task_returns_none_when_queue_is_empty():
    cursor = ScriptedCursor([None])
    result = worker_service(cursor).claim_ready_task("worker-a")
    assert result is None
    assert not cursor.insert_params
    assert not cursor.update_params


def test_claim_ready_task_rejects_task_that_changes_before_update():
    cursor = ScriptedCursor([
        (str(TASK), "ready"),
        None,
    ])

    with pytest.raises(WorkerCoordinationError, match="changed while being claimed"):
        worker_service(cursor).claim_ready_task("worker-a")

    # The lease insert is in the same database transaction as the failed
    # conditional update; PostgreSQL rolls the transaction back.
    assert any("worker_leases" in sql for sql, _ in cursor.insert_params)
    assert any("UPDATE" in sql for sql, _ in cursor.calls)


@pytest.mark.parametrize("worker_id", ["", " ", "bad\nworker", "x" * 129, None])
def test_claim_ready_task_rejects_invalid_worker_before_database_access(worker_id):
    cursor = ScriptedCursor()
    with pytest.raises(ValueError, match="worker"):
        worker_service(cursor).claim_ready_task(worker_id)
    assert not cursor.calls


@pytest.mark.parametrize("duration", [True, False, 4, 3601, 1.5, "60"])
def test_claim_ready_task_rejects_invalid_lease_duration(duration):
    cursor = ScriptedCursor()
    with pytest.raises(ValueError, match="Lease duration"):
        worker_service(cursor).claim_ready_task("worker-a", lease_seconds=duration)
    assert not cursor.calls


# ---------------------------------------------------------------------------
# WorkerCoordinator.heartbeat
# ---------------------------------------------------------------------------

def test_heartbeat_renews_exact_lease_and_returns_updated_timestamps():
    renewed = NOW + timedelta(seconds=2)
    expiry = renewed + timedelta(seconds=120)
    cursor = ScriptedCursor([(OLD, renewed, expiry)])
    service = worker_service(cursor)

    result = service.heartbeat(lease(), lease_seconds=120)

    assert result.task_id == TASK
    assert result.worker_id == "worker-a"
    assert result.token == TOKEN
    assert result.leased_at == OLD
    assert result.heartbeat_at == renewed
    assert result.expires_at == expiry

    sql, params = cursor.update_params[0]
    assert "worker_id = %s" in sql
    assert "lease_token = %s" in sql
    assert "expires_at > CURRENT_TIMESTAMP" in sql
    assert params[1:4] == (str(TASK), "worker-a", str(TOKEN))


def test_heartbeat_raises_lease_lost_when_lease_is_expired_or_mismatched():
    cursor = ScriptedCursor([None])

    with pytest.raises(LeaseLostError):
        worker_service(cursor).heartbeat(lease())


@pytest.mark.parametrize("duration", [True, 0, 4, 3601, 1.5, "60"])
def test_heartbeat_rejects_invalid_duration_before_database_access(duration):
    cursor = ScriptedCursor()

    with pytest.raises(ValueError, match="Lease duration"):
        worker_service(cursor).heartbeat(lease(), lease_seconds=duration)

    assert not cursor.calls


def test_heartbeat_rejects_invalid_worker_before_database_access():
    cursor = ScriptedCursor()
    original = lease()
    invalid = type(original)(
        task_id=original.task_id,
        worker_id="bad\nworker",
        token=original.token,
        leased_at=original.leased_at,
        heartbeat_at=original.heartbeat_at,
        expires_at=original.expires_at,
    )

    with pytest.raises(ValueError, match="worker"):
        worker_service(cursor).heartbeat(invalid)

    assert not cursor.calls
