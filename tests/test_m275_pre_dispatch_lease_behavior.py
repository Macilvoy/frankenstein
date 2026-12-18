from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

import core.orchestrator.workers as worker_module
from core.orchestrator.models import TaskStatus
from core.orchestrator.workers import WorkerCoordinator, WorkerLease, WorkerCoordinationError

TASK = UUID('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
ATTEMPT = UUID('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
TOKEN = UUID('cccccccc-cccc-4ccc-8ccc-cccccccccccc')
WORKER = 'm275-behavior-worker'


class Cursor:
    def __init__(self, expiry, *, worker=WORKER, metadata=None,
                 attempt_status='queued', pending=False,
                 task_status='executing', attempt_id=ATTEMPT,
                 database_now=None):
        self.expiry = expiry
        self.database_now = database_now or datetime.now(timezone.utc)
        self.worker = worker
        self.metadata = metadata or {}
        self.attempt_status = attempt_status
        self.pending = pending
        self.task_status = task_status
        self.attempt_id = attempt_id
        self.last_sql = ''
        self.calls = []
        self.writes = []
        self.rowcount = -1
        self.sequence = 0
        self.lease_read = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.last_sql = ' '.join(sql.split())
        self.calls.append(self.last_sql)
        self.rowcount = -1
        if self.last_sql.startswith(('UPDATE ', 'INSERT INTO', 'DELETE FROM')):
            self.writes.append(self.last_sql)
            self.rowcount = 1

    def fetchone(self):
        sql = self.last_sql
        if 'SELECT status, version, current_attempt_id' in sql:
            return (self.task_status, 7, self.attempt_id)
        if 'SELECT status, metadata, harness_id' in sql:
            return (self.attempt_status, self.metadata, 'codex')
        if 'SELECT worker_id, lease_token, expires_at' in sql:
            self.lease_read = True
            return (
                self.worker,
                TOKEN,
                self.expiry > self.database_now,
                self.database_now,
            )
        if 'SELECT 1 FROM' in sql and 'frank_task_controls' in sql:
            return (1,) if self.pending else None
        if 'COALESCE(MAX(sequence)' in sql:
            self.sequence += 1
            return (self.sequence,)
        raise AssertionError('Unexpected fetchone SQL: ' + sql)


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
        self.settings = SimpleNamespace(schema='public')
        self.connection = Connection(cursor)
        self.purposes = []
    def connect(self, *, purpose):
        self.purposes.append(purpose)
        return self.connection


def lease(now):
    return WorkerLease(
        task_id=TASK, worker_id=WORKER, token=TOKEN,
        leased_at=now - timedelta(seconds=30),
        heartbeat_at=now - timedelta(seconds=10),
        expires_at=now + timedelta(seconds=30),
    )


def invoke(cursor, now):
    coordinator = WorkerCoordinator(Database(cursor))
    return coordinator.fail_pre_dispatch_execution(
        lease(now), str(ATTEMPT), failure_type='request_validation_failed'
    )


def test_expired_lease_is_rejected_without_mutations():
    now = datetime.now(timezone.utc)
    cursor = Cursor(now - timedelta(seconds=1))
    with pytest.raises(WorkerCoordinationError, match='unexpired task lease'):
        invoke(cursor, now)
    assert cursor.writes == []


def test_valid_lease_finalizes_and_writes_two_events():
    now = datetime.now(timezone.utc)
    cursor = Cursor(now + timedelta(minutes=1))
    assert invoke(cursor, now) == TaskStatus.FAILED
    assert sum('INSERT INTO' in sql and 'frank_task_events' in sql
               for sql in cursor.writes) == 2
    assert any('UPDATE' in sql and 'frank_execution_attempts' in sql
               for sql in cursor.writes)
    assert any('UPDATE' in sql and 'frank_tasks' in sql
               for sql in cursor.writes)
    assert any('DELETE FROM' in sql and 'frank_worker_leases' in sql
               for sql in cursor.writes)


def test_expiry_is_checked_against_time_after_lease_lock(monkeypatch):
    before = datetime.now(timezone.utc)
    after = before + timedelta(seconds=5)
    cursor = Cursor(
        after - timedelta(seconds=1),
        database_now=after,
    )
    with pytest.raises(WorkerCoordinationError, match='unexpired task lease'):
        invoke(cursor, before)
    assert cursor.lease_read
    assert cursor.writes == []


def test_wrong_worker_is_rejected_without_mutations():
    now = datetime.now(timezone.utc)
    cursor = Cursor(now + timedelta(minutes=1), worker='different-worker')
    with pytest.raises(WorkerCoordinationError, match='unexpired task lease'):
        invoke(cursor, now)
    assert cursor.writes == []


def test_dispatch_intent_preserves_attempt_and_lease():
    now = datetime.now(timezone.utc)
    cursor = Cursor(now + timedelta(minutes=1), metadata={'dispatch_state': 'started'})
    with pytest.raises(WorkerCoordinationError, match='Dispatch intent exists'):
        invoke(cursor, now)
    assert cursor.writes == []
    assert not cursor.lease_read


def test_pending_control_prevents_pre_dispatch_finalization():
    now = datetime.now(timezone.utc)
    cursor = Cursor(now + timedelta(minutes=1), pending=True)
    with pytest.raises(WorkerCoordinationError, match='control is pending'):
        invoke(cursor, now)
    assert cursor.writes == []


def test_nonqueued_attempt_is_not_finalized():
    now = datetime.now(timezone.utc)
    cursor = Cursor(now + timedelta(minutes=1), attempt_status='running')
    with pytest.raises(WorkerCoordinationError, match='no longer queued'):
        invoke(cursor, now)
    assert cursor.writes == []


def test_lock_order_is_task_attempt_lease_then_control():
    now = datetime.now(timezone.utc)
    cursor = Cursor(now + timedelta(minutes=1))
    invoke(cursor, now)
    selects = [sql for sql in cursor.calls if sql.startswith('SELECT')
               and 'FOR UPDATE' in sql]
    assert len(selects) == 3
    assert 'frank_tasks' in selects[0]
    assert 'frank_execution_attempts' in selects[1]
    assert 'frank_worker_leases' in selects[2]

