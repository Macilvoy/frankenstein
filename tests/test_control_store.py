from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.control.contracts import ControlError, ControlOperation
from core.control.store import (
    ControlOperationConflict,
    ControlOperationNotFound,
    PostgresControlStore,
)
from core.orchestrator.database import DatabaseRuntime, DatabaseSettings


class Cursor:
    def __init__(self):
        self.row = None
        self.rows = []
        self.sequence = 0
        self.operations = {}
        self.events = []
        self.lock_acquired = False
        self.last_lock_acquired = False
        self.commits = 0
        self.lock_keys = []
        self.fail_unlock = False

    def execute(self, sql, params=None):
        statement = " ".join(sql.split())
        if statement.startswith("SET TRANSACTION"):
            pass
        elif statement.startswith("SELECT pg_try_advisory_lock"):
            self.lock_keys.append(params[0])
            acquired = not self.lock_acquired
            self.row = (acquired,)
            self.last_lock_acquired = acquired
            if acquired:
                self.lock_acquired = True
        elif statement.startswith("SELECT pg_advisory_unlock"):
            if self.fail_unlock:
                raise RuntimeError("simulated unlock failure")
            self.lock_keys.append(params[0])
            self.row = (self.lock_acquired,)
            self.lock_acquired = False
        elif statement.startswith("INSERT INTO") and "frank_control_operations" in statement:
            initial_state = "running" if "'running'" in statement else "queued"
            self.operations[params[0]] = {
                "id": params[0], "type": params[1], "state": initial_state,
                "submitted": params[2], "progress": None, "result": {},
                "code": None, "message": None, "retryable": None,
                "request_context": __import__("json").loads(params[3]),
                "version": 2 if initial_state == "running" else 1,
            }
        elif statement.startswith("SELECT COALESCE(MAX(sequence)") and "+ 1 FROM" in statement:
            self.row = (self.sequence + 1,)
        elif statement.startswith("SELECT COALESCE(MAX(sequence)") and "frank_control_events" in statement:
            self.row = (self.sequence,)
        elif statement.startswith("INSERT INTO") and "frank_control_events" in statement:
            self.sequence += 1
            self.events.append((params[0], params[2], params[3], params[4], params[5]))
        elif statement.startswith("SELECT state FROM") and "frank_control_operations" in statement:
            item = self.operations.get(params[0])
            self.row = (item["state"],) if item else None
        elif statement.startswith("SELECT 1 FROM") and "frank_control_operations" in statement:
            self.row = (1,) if params[0] in self.operations else None
        elif "FROM" in statement and "frank_control_operations" in statement and "ORDER BY submitted_at DESC" in statement:
            values = list(self.operations.values())
            if "WHERE state = %s" in statement:
                values = [item for item in values if item["state"] == params[0]]
            values.sort(key=lambda item: (item["submitted"], item["id"]), reverse=True)
            self.rows = [
                (item["id"], item["type"], item["state"], item["submitted"],
                 item["progress"], item["result"], item["code"], item["message"],
                 item["retryable"], item["request_context"], item["version"])
                for item in values[:params[-1]]
            ]
        elif "FROM" in statement and "frank_control_operations" in statement:
            item = self.operations.get(params[0])
            if item is None:
                self.row = None
            else:
                self.row = (
                    item["id"], item["type"], item["state"], item["submitted"],
                    item["progress"], item["result"], item["code"], item["message"],
                    item["retryable"], item["request_context"], item["version"],
                )
        elif statement.startswith("UPDATE") and "frank_control_operations" in statement:
            item = self.operations[params[6]]
            (item["state"], item["progress"], raw, item["code"],
             item["message"], item["retryable"]) = params[:6]
            import json
            item["result"] = json.loads(raw)
            item["version"] += 1
        elif "FROM" in statement and "frank_control_events" in statement:
            self.rows = [
                (event[0], event[1], event[2], event[3], {})
                for event in self.events if event[1] > params[1]
            ]
        else:
            self.row = None
            self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def fetchone(self):
        return self.row

    def fetchall(self):
        return self.rows


class Connection:
    def __init__(self, cursor):
        self._cursor = cursor
    def __enter__(self):
        return self
    def __exit__(self, *args):
        # Closing the fake connection releases only a lock this connection
        # actually acquired; a pre-existing lock belongs to another session.
        if self._cursor.last_lock_acquired:
            self._cursor.lock_acquired = False
        return False
    def transaction(self):
        return self
    def cursor(self):
        return self._cursor
    def commit(self):
        self._cursor.commits += 1


def make_store():
    cursor = Cursor()
    settings = DatabaseSettings("postgresql", "public", "pg0")
    database = DatabaseRuntime(settings, lambda settings, *, purpose: Connection(cursor))
    return PostgresControlStore(database), cursor


def operation():
    return ControlOperation(
        "operation-1", "environment.install", "queued",
        datetime.now(timezone.utc), request_context={"identifier": "postgresql"},
    )


@pytest.mark.parametrize("method", ["create_operation", "create_running_operation"])
def test_control_store_validates_request_context_before_opening_database(method):
    store, _ = make_store()

    class TrackingDatabase:
        def __init__(self, database):
            self._database = database
            self.settings = database.settings
            self.connect_calls = 0

        def connect(self, *, purpose):
            self.connect_calls += 1
            return self._database.connect(purpose=purpose)

    database = TrackingDatabase(store.database)
    store.database = database
    invalid = ControlOperation(
        "operation-1", "environment.install", "queued",
        datetime.now(timezone.utc), request_context={"oversized": 10 ** 5000},
    )

    with pytest.raises(ValueError):
        if method == "create_operation":
            store.create_operation(invalid, event_id="event-1")
        else:
            store.create_running_operation(
                invalid, queued_event_id="event-1", running_event_id="event-2",
            )

    assert database.connect_calls == 0


def test_control_store_creates_operation_and_initial_event() -> None:
    store, cursor = make_store()
    created = store.create_operation(operation(), event_id="event-1")
    assert created.state == "queued"
    snapshot = store.get_operation("operation-1")
    assert snapshot.state == "queued"
    assert snapshot.version == 1
    assert snapshot.request_context == {"identifier": "postgresql"}
    assert cursor.operations["operation-1"]["state"] == "queued"
    assert cursor.events[0][1:3] == (1, "operation.queued")


def test_control_store_append_event_returns_the_same_normalized_payload_it_persists() -> None:
    store, cursor = make_store()
    store.create_operation(operation(), event_id="event-1")
    observed_at = datetime(
        2026, 12, 24, 12, 30, tzinfo=timezone(timedelta(hours=2)),
    )

    event = store.append_event(
        "operation-1",
        event_id="event-observation",
        event_type="operation.observation",
        payload={
            "observed_at": observed_at,
            "nested": ({"observed_at": observed_at},),
        },
    )

    expected = "2026-12-24T10:30:00+00:00"
    assert event.payload["observed_at"] == expected
    assert event.payload["nested"][0]["observed_at"] == expected
    import json
    persisted = json.loads(cursor.events[-1][4])
    assert persisted == {
        "observed_at": expected,
        "nested": [{"observed_at": expected}],
    }


def test_control_store_append_event_uses_immutable_preconnection_payload_snapshot():
    store, cursor = make_store()
    store.create_operation(operation(), event_id="event-created")
    payload = {"status": "validated"}
    database = store.database

    class MutatingDatabase:
        settings = database.settings

        def connect(self, *, purpose):
            payload["status"] = object()
            return database.connect(purpose=purpose)

    store.database = MutatingDatabase()
    event = store.append_event(
        "operation-1", event_id="event-snapshot",
        event_type="operation.observation", payload=payload,
    )

    assert event.payload == {"status": "validated"}
    import json
    assert json.loads(cursor.events[-1][4]) == {"status": "validated"}


def test_control_store_transition_uses_immutable_preconnection_event_payload_snapshot():
    store, cursor = make_store()
    store.create_operation(operation(), event_id="event-created")
    payload = {"audit": {"status": "validated"}}
    database = store.database

    class MutatingDatabase:
        settings = database.settings

        def connect(self, *, purpose):
            payload["audit"]["status"] = object()
            return database.connect(purpose=purpose)

    store.database = MutatingDatabase()
    running = store.transition_operation(
        "operation-1", target_state="running", event_id="event-transition-snapshot",
        event_payload=payload,
    )

    assert running.state == "running"
    import json
    persisted = json.loads(cursor.events[-1][4])
    assert persisted["audit"] == {"status": "validated"}


def test_control_store_transitions_atomically_and_replays_ordered_events() -> None:
    store, cursor = make_store()
    store.create_operation(operation(), event_id="event-1")
    running = store.transition_operation(
        "operation-1", target_state="running", event_id="event-2",
        expected_version=1,
    )
    assert running.state == "running"
    assert running.version == 2
    assert cursor.operations["operation-1"]["version"] == 2
    progressing = store.transition_operation(
        "operation-1", target_state="running", event_id="event-progress",
        progress_percent=45, expected_version=2,
    )
    assert progressing.progress_percent == 45
    assert progressing.version == 3
    assert store.get_operation("operation-1").version == 3
    assert cursor.operations["operation-1"]["version"] == 3
    assert [event[2] for event in cursor.events] == [
        "operation.queued", "operation.running", "operation.progress",
    ]
    replayed = store.list_events("operation-1", after_sequence=1, limit=10)
    assert [event.sequence for event in replayed] == [2, 3]
    assert replayed[-1].event_type == "operation.progress"


def test_control_store_cancels_queued_operation_with_audited_terminal_event():
    store, cursor = make_store()
    # The fake database uses one shared cursor, unlike real independent lock
    # and read/write sessions. Lock acquisition/release has separate coverage.
    store.operation_exclusive_lock = lambda operation_id: nullcontext()
    store.create_operation(operation(), event_id="event-created")

    cancelled = store.cancel_queued_operation("operation-1")

    assert cancelled.state == "cancelled"
    assert cancelled.version == 2
    assert cursor.operations["operation-1"]["state"] == "cancelled"
    assert cursor.events[-1][2] == "operation.cancelled"
    assert __import__("json").loads(cursor.events[-1][4])["cancellation"] == "operator_requested"


def test_control_store_does_not_cancel_running_operation_without_owner_signal():
    store, cursor = make_store()
    store.create_running_operation(
        operation(), queued_event_id="event-queued", running_event_id="event-running",
    )

    with pytest.raises(ControlOperationConflict, match="Only queued operations"):
        store.cancel_queued_operation("operation-1")

    assert store.get_operation("operation-1").state == "running"
    assert [event[2] for event in cursor.events] == ["operation.queued", "operation.running"]


def test_control_store_rejects_stale_and_terminal_transitions() -> None:
    store, _ = make_store()
    store.create_operation(operation(), event_id="event-1")
    with pytest.raises(ControlOperationConflict, match="version changed"):
        store.transition_operation(
            "operation-1", target_state="running", event_id="event-2",
            expected_version=99,
        )
    store.transition_operation(
        "operation-1", target_state="running", event_id="event-3",
    )
    store.transition_operation(
        "operation-1", target_state="succeeded", event_id="event-4",
        result={"installed": True}, expected_version=2,
    )
    with pytest.raises(ControlOperationConflict, match="Invalid"):
        store.transition_operation(
            "operation-1", target_state="running", event_id="event-5",
        )


def test_control_store_failed_state_requires_structured_error() -> None:
    store, _ = make_store()
    store.create_operation(operation(), event_id="event-1")
    store.transition_operation(
        "operation-1", target_state="running", event_id="event-2",
    )
    with pytest.raises(ValueError, match="structured error"):
        store.transition_operation(
            "operation-1", target_state="failed", event_id="event-3",
        )
    failed = store.transition_operation(
        "operation-1", target_state="failed", event_id="event-4",
        error=ControlError("operation_failed", "Operation failed."),
    )
    assert failed.state == "failed"
    assert failed.error.code == "operation_failed"


def test_control_store_requires_existing_nonterminal_operation_for_events() -> None:
    store, _ = make_store()
    with pytest.raises(ControlOperationNotFound):
        store.append_event(
            "missing", event_id="event-1", event_type="operation.output",
        )
    store.create_operation(operation(), event_id="event-2")
    event = store.append_event(
        "operation-1", event_id="event-3", event_type="operation.output",
        payload={"percent": 25},
    )
    assert event.sequence == 2


def test_control_store_preserves_progress_and_rejects_events_after_terminal_state() -> None:
    store, _ = make_store()
    store.create_operation(operation(), event_id="event-1")
    store.transition_operation(
        "operation-1", target_state="running", event_id="event-2",
        progress_percent=62,
    )
    succeeded = store.transition_operation(
        "operation-1", target_state="succeeded", event_id="event-3",
        result={"complete": True},
    )
    assert succeeded.progress_percent == 100.0
    with pytest.raises(ControlOperationConflict, match="Terminal"):
        store.append_event(
            "operation-1", event_id="event-4", event_type="operation.output",
        )


def test_control_store_lists_recent_operations_with_optional_state_filter() -> None:
    store, cursor = make_store()
    store.create_operation(operation(), event_id="event-1")
    store.transition_operation(
        "operation-1", target_state="running", event_id="event-2",
    )

    all_operations = store.list_operations(limit=10)
    running = store.list_operations(state="running", limit=10)

    assert [item.operation_id for item in all_operations] == ["operation-1"]
    assert all_operations[0].version == 2
    assert [item.state for item in running] == ["running"]
    with pytest.raises(ValueError, match="state filter"):
        store.list_operations(state="unknown")


def test_control_store_requires_monotonic_explicit_running_progress() -> None:
    store, _ = make_store()
    store.create_operation(operation(), event_id="event-1")
    store.transition_operation(
        "operation-1", target_state="running", event_id="event-2",
        progress_percent=60,
    )
    with pytest.raises(ValueError, match="cannot move backwards"):
        store.transition_operation(
            "operation-1", target_state="running", event_id="event-3",
            progress_percent=40,
        )
    with pytest.raises(ValueError, match="requires progress_percent"):
        store.transition_operation(
            "operation-1", target_state="running", event_id="event-4",
        )


def test_control_store_persists_reconciliation_metadata_without_overriding_lifecycle_fields() -> None:
    import json

    store, cursor = make_store()
    store.create_operation(operation(), event_id="event-1")
    store.transition_operation(
        "operation-1", target_state="running", event_id="event-2",
    )
    store.transition_operation(
        "operation-1", target_state="succeeded", event_id="event-3",
        result={"service_state": "running"}, expected_version=2,
        event_payload={
            "reconciled": True,
            "evidence_reference": "service-inspection:postgresql:healthy",
        },
    )

    event_payload = json.loads(cursor.events[-1][4])
    assert event_payload["from_state"] == "running"
    assert event_payload["to_state"] == "succeeded"
    assert event_payload["reconciled"] is True
    assert event_payload["evidence_reference"] == (
        "service-inspection:postgresql:healthy"
    )

    with pytest.raises(ValueError, match="cannot override lifecycle fields"):
        store.transition_operation(
            "operation-1", target_state="succeeded", event_id="event-4",
            event_payload={"to_state": "failed"},
        )


def test_control_store_operation_exclusive_lock_is_acquired_and_released():
    store, cursor = make_store()
    with store.operation_exclusive_lock("operation-1"):
        assert cursor.lock_acquired is True
        assert cursor.commits == 1  # acquisition SELECT transaction already ended
    assert cursor.lock_acquired is False
    assert cursor.commits == 2  # unlock SELECT transaction also ended
    assert cursor.lock_keys == [
        "frankenstein.control.operation:public:operation-1",
        "frankenstein.control.operation:public:operation-1",
    ]


def test_control_store_operation_exclusive_lock_is_nonblocking_when_already_held():
    store, cursor = make_store()
    cursor.lock_acquired = True
    with pytest.raises(ControlOperationConflict, match="already executing or reconciling"):
        with store.operation_exclusive_lock("operation-1"):
            pytest.fail("A contending reconciler must not enter the critical section")
    assert cursor.lock_acquired is True


def test_control_store_creates_running_snapshot_and_both_events_atomically():
    store, cursor = make_store()
    running = store.create_running_operation(
        operation(), queued_event_id="event-queued", running_event_id="event-running",
    )
    assert running.state == "running"
    assert running.version == 2
    assert cursor.operations["operation-1"]["state"] == "running"
    assert cursor.operations["operation-1"]["version"] == 2
    assert [event[2] for event in cursor.events] == [
        "operation.queued", "operation.running",
    ]


def test_control_store_rejects_duplicate_event_ids_for_atomic_running_creation():
    store, _ = make_store()
    with pytest.raises(ValueError, match="distinct"):
        store.create_running_operation(
            operation(), queued_event_id="same-event", running_event_id="same-event",
        )


def test_control_store_reconnect_reads_snapshot_and_lookahead_events():
    store, cursor = make_store()
    store.create_running_operation(
        operation(), queued_event_id="event-queued", running_event_id="event-running",
    )
    operation_snapshot, events = store.reconnect_operation(
        "operation-1", after_sequence=0, limit=1,
    )
    assert operation_snapshot.state == "running"
    assert operation_snapshot.version == 2
    assert [event.sequence for event in events] == [1, 2]


def test_control_store_operation_exclusive_lock_releases_and_commits_after_handler_error():
    store, cursor = make_store()
    with pytest.raises(RuntimeError, match="simulated handler failure"):
        with store.operation_exclusive_lock("operation-1"):
            assert cursor.commits == 1
            raise RuntimeError("simulated handler failure")
    assert cursor.lock_acquired is False
    assert cursor.commits == 2


def test_control_store_reconnect_rejects_cursor_ahead_of_event_stream():
    store, _ = make_store()
    store.create_running_operation(
        operation(), queued_event_id="event-queued", running_event_id="event-running",
    )
    with pytest.raises(ValueError, match="ahead of the operation event stream"):
        store.reconnect_operation("operation-1", after_sequence=3, limit=10)


def test_control_store_rejects_new_operation_with_noninitial_version():
    invalid = ControlOperation(
        "operation-invalid-version", "services.start", "queued",
        datetime.now(timezone.utc), version=4,
    )
    store, _ = make_store()
    with pytest.raises(ValueError, match="version 1"):
        store.create_operation(invalid, event_id="event-invalid-version")
    with pytest.raises(ValueError, match="version 1"):
        store.create_running_operation(
            invalid, queued_event_id="event-invalid-queued",
            running_event_id="event-invalid-running",
        )


def test_control_store_event_replay_rejects_unknown_operation():
    store, _ = make_store()
    with pytest.raises(ControlOperationNotFound):
        store.list_events("operation-missing", after_sequence=0, limit=10)


def test_control_store_event_replay_rejects_cursor_ahead_of_stream():
    store, _ = make_store()
    store.create_running_operation(
        operation(), queued_event_id="event-queued", running_event_id="event-running",
    )
    with pytest.raises(ValueError, match="ahead of the operation event stream"):
        store.list_events("operation-1", after_sequence=3, limit=10)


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
def test_control_store_generic_append_cannot_forge_lifecycle_events(event_type):
    store, _ = make_store()
    store.create_operation(operation(), event_id="event-initial")
    with pytest.raises(ValueError, match="Lifecycle events must be written"):
        store.append_event(
            "operation-1", event_id="event-forged", event_type=event_type,
        )
    assert [event.event_type for event in store.list_events(
        "operation-1", after_sequence=0, limit=10,
    )] == ["operation.queued"]


def test_control_store_preserves_handler_error_when_unlock_also_fails():
    store, cursor = make_store()
    cursor.fail_unlock = True
    with pytest.raises(RuntimeError, match="simulated handler failure"):
        with store.operation_exclusive_lock("operation-1"):
            raise RuntimeError("simulated handler failure")
    assert cursor.lock_acquired is False



def test_control_store_rejects_non_string_json_object_keys_before_database_access():
    store, cursor = make_store()
    with pytest.raises(TypeError, match="keys must be strings"):
        store.append_event(
            "operation-1", event_id="event-invalid-key",
            event_type="operation.output", payload={1: "ambiguous"},
        )
    assert cursor.commits == 0
    assert cursor.events == []


def test_control_store_rejects_naive_datetimes_in_event_payloads():
    store, cursor = make_store()
    with pytest.raises(ValueError, match="must include a timezone"):
        store.append_event(
            "operation-1", event_id="event-naive-time",
            event_type="operation.output",
            payload={"observed_at": datetime(2026, 12, 24, 1, 0, 0)},
        )
    assert cursor.commits == 0
    assert cursor.events == []


def test_control_store_normalizes_aware_event_datetimes_to_utc():
    import json
    from datetime import timedelta

    store, cursor = make_store()
    store.create_operation(operation(), event_id="event-created")
    observed = datetime(2026, 12, 24, 3, 0, tzinfo=timezone(timedelta(hours=2)))
    store.append_event(
        "operation-1", event_id="event-aware-time",
        event_type="operation.observation", payload={"observed_at": observed},
    )
    payload = json.loads(cursor.events[-1][4])
    assert payload["observed_at"] == "2026-12-24T01:00:00+00:00"



@pytest.mark.parametrize(
    "progress",
    [float("nan"), float("inf"), float("-inf"), 10 ** 5000],
    ids=["nan", "positive-inf", "negative-inf", "oversized-int"],
)
def test_control_store_rejects_nonfinite_progress_before_database_access(progress):
    store, cursor = make_store()
    with pytest.raises(ValueError, match="progress"):
        store.transition_operation(
            "operation-1", target_state="running", event_id="event-invalid-progress",
            progress_percent=progress,
        )
    assert cursor.commits == 0


def test_control_store_rejects_failed_result_before_database_access():
    store, cursor = make_store()
    with pytest.raises(ValueError, match="Only succeeded operations"):
        store.transition_operation(
            "operation-1",
            target_state="failed",
            event_id="event-failed-result",
            result={"partial_success": True},
            error=ControlError("operation_failed", "Operation failed."),
        )
    assert cursor.commits == 0
    assert cursor.operations == {}


@pytest.mark.parametrize(
    "result",
    [
        {1: "invalid-key"},
        {"value": float("nan")},
        {"value": float("inf")},
    ],
)
def test_control_store_rejects_invalid_result_json_before_database_access(result):
    store, cursor = make_store()
    with pytest.raises((TypeError, ValueError)):
        store.transition_operation(
            "operation-1",
            target_state="succeeded",
            event_id="event-invalid-result",
            result=result,
        )
    assert cursor.commits == 0
    assert cursor.operations == {}
