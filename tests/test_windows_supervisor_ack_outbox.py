from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core.orchestrator.database import DatabaseRuntime, DatabaseSettings
from integrations.windows_supervisor_ack_outbox import (
    PostgresSupervisorAckOutbox,
    SupervisorAckOutboxError,
)


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.rowcount = 0
        self._one = None
        self._all = []
        self.statements = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, sql, params=()):
        self.statements.append(" ".join(sql.split()).lower())
        normalized = " ".join(sql.split()).lower()
        if normalized.startswith("select t.status"):
            self._one = self.db.identity_row
        elif normalized.startswith("insert into") and "terminal_ack_outbox" in normalized:
            self.db.inserted = tuple(params)
            self.rowcount = 1
        elif normalized.startswith("select execution_id") and "where state='pending'" in normalized:
            self._all = [self.db.saved_row]
        elif normalized.startswith("select execution_id"):
            self._one = self.db.saved_row
        elif normalized.startswith("select state"):
            self._one = ("acknowledged",)
        elif normalized.startswith("update") and "terminal_ack_outbox" in normalized:
            self.rowcount = 1
        elif normalized.startswith("select execution_id") and "where state" in normalized:
            self._all = [self.db.saved_row]
        else:
            raise AssertionError(f"Unexpected SQL: {normalized}")

    def fetchone(self):
        return self._one

    def fetchall(self):
        return self._all


class _Connection:
    def __init__(self, db):
        self.db = db

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def cursor(self):
        cursor = _Cursor(self.db)
        self.db.statements = cursor.statements
        return cursor


class _Database:
    def __init__(self, identity_row):
        self.identity_row = identity_row
        self.inserted = None
        self.statements = []
        self.saved_row = (
            "execution-1", "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002", "hermes", "root-1",
            "a" * 32, 1234, "pending", datetime.now(timezone.utc),
        )
        self.runtime = DatabaseRuntime(
            DatabaseSettings("postgresql", "public", "pg0"),
            lambda _settings, *, purpose: _Connection(self),
        )

    def connect(self, *, purpose):
        return self.runtime.connect(purpose=purpose)


def _valid_identity():
    return (
        "executing",
        "00000000-0000-0000-0000-000000000002",
        "succeeded", "hermes", "execution-1", "root-1", "a" * 32, "1234",
    )


def test_outbox_persists_only_verified_reconnect_identity():
    db = _Database(_valid_identity())
    store = PostgresSupervisorAckOutbox(db.runtime)

    record = store.record_pending(
        task_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
    )

    assert record.execution_id == "execution-1"
    assert record.root_id == "root-1"
    assert record.endpoint_id == "a" * 32
    assert record.state == "pending"
    assert db.inserted == (
        "execution-1",
        "00000000-0000-0000-0000-000000000001",
        "00000000-0000-0000-0000-000000000002",
        "hermes", "root-1", "a" * 32, 1234,
    )
    identity_query = next(sql for sql in db.statements if sql.startswith("select t.status"))
    assert "native_root_id" in identity_query
    assert "native_endpoint_id" in identity_query
    assert "native_process_id" in identity_query


@pytest.mark.parametrize(
    "identity",
    [
        ("executing", "wrong-attempt", "succeeded", "hermes", "execution-1", "root-1", "a" * 32, "1234"),
        ("executing", "00000000-0000-0000-0000-000000000002", "running", "hermes", "execution-1", "root-1", "a" * 32, "1234"),
        ("executing", "00000000-0000-0000-0000-000000000002", "succeeded", "hermes", "execution-1", None, "a" * 32, "1234"),
        ("executing", "00000000-0000-0000-0000-000000000002", "succeeded", "hermes", "execution-1", "root-1", "bad-endpoint", "1234"),
    ],
)
def test_outbox_rejects_incomplete_or_mismatched_identity(identity):
    store = PostgresSupervisorAckOutbox(_Database(identity).runtime)

    with pytest.raises(SupervisorAckOutboxError):
        store.record_pending(
            task_id="00000000-0000-0000-0000-000000000001",
            attempt_id="00000000-0000-0000-0000-000000000002",
        )


def test_outbox_acknowledgement_is_idempotent():
    store = PostgresSupervisorAckOutbox(_Database(_valid_identity()).runtime)

    assert store.mark_acknowledged("execution-1") is True



def test_outbox_lists_only_pending_records_with_bounded_limit():
    db = _Database(_valid_identity())
    store = PostgresSupervisorAckOutbox(db.runtime)

    pending = store.list_pending(limit=25)

    assert len(pending) == 1
    assert pending[0].execution_id == "execution-1"
    with pytest.raises(ValueError):
        store.list_pending(limit=0)


def test_outbox_rechecks_terminal_task_attempt_and_all_reconnect_identity_fields():
    from integrations.windows_supervisor_ack_outbox import PendingSupervisorAck

    identity = (
        "completed",
        "00000000-0000-0000-0000-000000000002",
        "succeeded", "hermes", "execution-1", "root-1", "a" * 32, "1234",
    )
    database = _Database(identity)
    store = PostgresSupervisorAckOutbox(database.runtime)
    item = PendingSupervisorAck(
        execution_id="execution-1",
        task_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        harness_id="hermes",
        root_id="root-1",
        endpoint_id="a" * 32,
        supervisor_pid=1234,
        state="pending",
        created_at=datetime.now(timezone.utc),
    )

    assert store.is_task_attempt_terminal(item) is True
    identity_query = next(sql for sql in database.statements if sql.startswith("select t.status"))
    assert "native_root_id" in identity_query
    assert "native_endpoint_id" in identity_query
    assert "native_process_id" in identity_query


def test_outbox_does_not_allow_recovery_ack_before_task_finalization():
    from integrations.windows_supervisor_ack_outbox import PendingSupervisorAck

    identity = _valid_identity()
    store = PostgresSupervisorAckOutbox(_Database(identity).runtime)
    item = PendingSupervisorAck(
        execution_id="execution-1",
        task_id="00000000-0000-0000-0000-000000000001",
        attempt_id="00000000-0000-0000-0000-000000000002",
        harness_id="hermes",
        root_id="root-1",
        endpoint_id="a" * 32,
        supervisor_pid=1234,
        state="pending",
        created_at=datetime.now(timezone.utc),
    )

    assert store.is_task_attempt_terminal(item) is False
