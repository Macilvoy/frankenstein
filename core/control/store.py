from __future__ import annotations

import json
import math
from contextlib import contextmanager
import re
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import uuid4

from core.control.contracts import ControlError, ControlEvent, ControlOperation
from core.orchestrator.database import DatabaseRuntime


class ControlStoreError(RuntimeError):
    """A durable Control API operation could not be read or changed."""


class ControlOperationNotFound(ControlStoreError):
    """The requested durable operation does not exist."""


class ControlOperationConflict(ControlStoreError):
    """The operation state changed or the requested transition is invalid."""


def _json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        normalized: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError("Control store JSON object keys must be strings.")
            normalized[key] = _json_value(item)
        return normalized
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Control store datetimes must include a timezone.")
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise TypeError("Control store payload contains a non-JSON value.")


def _mapping(value: Any) -> Mapping[str, Any]:
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, Mapping):
        raise ControlStoreError("Persisted control JSON value is invalid.")
    return value


def _operation(row: tuple[Any, ...]) -> ControlOperation:
    error = None
    if row[6] is not None:
        error = ControlError(row[6], row[7], row[8])
    return ControlOperation(
        operation_id=row[0],
        operation_type=row[1],
        state=row[2],
        submitted_at=row[3],
        progress_percent=row[4],
        result=_mapping(row[5] or {}),
        error=error,
        version=row[10] if len(row) > 10 else (row[9] if len(row) > 9 else 1),
        request_context=_mapping(row[9] or {}) if len(row) > 10 else {},
    )


def _event(row: tuple[Any, ...]) -> ControlEvent:
    return ControlEvent(
        event_id=row[0],
        sequence=row[1],
        event_type=row[2],
        occurred_at=row[3],
        payload=_mapping(row[4] or {}),
    )


class PostgresControlStore:
    """Durable operation snapshots and replayable events.

    This store is non-owning: migrations and connection lifecycle remain the
    caller's responsibility. Every state change and its event share a single
    database transaction. Event sequence numbers are allocated while holding
    the parent operation row lock.
    """

    @staticmethod
    def _validate_token(value: str, label: str) -> str:
        if not isinstance(value, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", value
        ):
            raise ValueError(f"Invalid {label}.")
        return value

    _TRANSITIONS = {
        "queued": frozenset({"running", "cancelled"}),
        "running": frozenset({"running", "succeeded", "failed", "cancelled"}),
        "succeeded": frozenset(),
        "failed": frozenset(),
        "cancelled": frozenset(),
    }

    def __init__(self, database: DatabaseRuntime) -> None:
        if not isinstance(database, DatabaseRuntime):
            raise TypeError("A DatabaseRuntime is required.")
        schema = database.settings.schema
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid database schema.")
        self.database = database
        self._schema = f'"{schema}"'

    @property
    def _operations(self) -> str:
        return f"{self._schema}.frank_control_operations"

    @property
    def _events(self) -> str:
        return f"{self._schema}.frank_control_events"

    @staticmethod
    def _append_event(cursor, events: str, operation_id: str, event_id: str,
                      event_type: str, payload: Mapping[str, Any]) -> ControlEvent:
        cursor.execute(
            f"SELECT COALESCE(MAX(sequence), 0) + 1 FROM {events} WHERE operation_id = %s",
            (operation_id,),
        )
        sequence = cursor.fetchone()[0]
        occurred_at = datetime.now(timezone.utc)
        normalized_payload = _json_value(payload)
        serialized_payload = json.dumps(normalized_payload, allow_nan=False)
        cursor.execute(
            f"""INSERT INTO {events}
                (event_id, operation_id, sequence, event_type, occurred_at, payload)
                VALUES (%s, %s, %s, %s, %s, %s::jsonb)""",
            (event_id, operation_id, sequence, event_type, occurred_at,
             serialized_payload),
        )
        return ControlEvent(
            event_id, sequence, event_type, occurred_at, normalized_payload,
        )

    def create_operation(self, operation: ControlOperation, *, event_id: str) -> ControlOperation:
        if not isinstance(operation, ControlOperation):
            raise TypeError("A ControlOperation is required.")
        self._validate_token(event_id, "control event identifier")
        if operation.state != "queued":
            raise ValueError("New durable operations must start in queued state.")
        if operation.version != 1:
            raise ValueError("New durable operations must start at version 1.")
        if operation.error is not None or operation.progress_percent is not None or operation.result:
            raise ValueError("New durable operations cannot contain completion data.")
        serialized_request_context = json.dumps(
            _json_value(operation.request_context), allow_nan=False,
        )
        with self.database.connect(purpose="control.operation.create") as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"""INSERT INTO {self._operations}
                            (operation_id, operation_type, state, submitted_at, request_context)
                            VALUES (%s, %s, 'queued', %s, %s::jsonb)""",
                        (operation.operation_id, operation.operation_type, operation.submitted_at,
                         serialized_request_context),
                    )
                    self._append_event(
                        cursor, self._events, operation.operation_id, event_id,
                        "operation.queued", {"operation_type": operation.operation_type},
                    )
        return operation

    def create_running_operation(
        self,
        operation: ControlOperation,
        *,
        queued_event_id: str,
        running_event_id: str,
    ) -> ControlOperation:
        """Atomically persist the queued and running lifecycle before side effects.

        This removes the crash window in which a process could persist a queued
        row, die before its running transition, and leave an operation that
        cannot safely be distinguished from work that never started.
        """
        if not isinstance(operation, ControlOperation):
            raise TypeError("A ControlOperation is required.")
        self._validate_token(queued_event_id, "queued event identifier")
        self._validate_token(running_event_id, "running event identifier")
        if queued_event_id == running_event_id:
            raise ValueError("Lifecycle event identifiers must be distinct.")
        if operation.state != "queued":
            raise ValueError("New durable operations must start in queued state.")
        if operation.version != 1:
            raise ValueError("New durable operations must start at version 1.")
        if operation.error is not None or operation.progress_percent is not None or operation.result:
            raise ValueError("New durable operations cannot contain completion data.")
        serialized_request_context = json.dumps(
            _json_value(operation.request_context), allow_nan=False,
        )
        with self.database.connect(purpose="control.operation.create_running") as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"""INSERT INTO {self._operations}
                            (operation_id, operation_type, state, submitted_at,
                             request_context, version)
                            VALUES (%s, %s, 'running', %s, %s::jsonb, 2)""",
                        (operation.operation_id, operation.operation_type,
                         operation.submitted_at, serialized_request_context),
                    )
                    self._append_event(
                        cursor, self._events, operation.operation_id, queued_event_id,
                        "operation.queued", {"operation_type": operation.operation_type},
                    )
                    self._append_event(
                        cursor, self._events, operation.operation_id, running_event_id,
                        "operation.running", {"from_state": "queued", "to_state": "running"},
                    )
        return ControlOperation(
            operation_id=operation.operation_id,
            operation_type=operation.operation_type,
            state="running",
            submitted_at=operation.submitted_at,
            version=2,
            request_context=operation.request_context,
        )

    def get_operation(self, operation_id: str) -> ControlOperation:
        self._validate_token(operation_id, "operation identifier")
        with self.database.connect(purpose="control.operation.read") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT operation_id, operation_type, state, submitted_at,
                               progress_percent, result, error_code,
                               error_message, error_retryable, request_context, version
                        FROM {self._operations} WHERE operation_id = %s""",
                    (operation_id,),
                )
                row = cursor.fetchone()
        if row is None:
            raise ControlOperationNotFound("Control operation was not found.")
        # Keep the persisted column projection explicit and stable.
        return _operation(row)

    def reconnect_operation(
        self,
        operation_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> tuple[ControlOperation, tuple[ControlEvent, ...]]:
        """Read a consistent operation snapshot and event page from one MVCC view.

        One lookahead event is included so callers can report exact pagination
        state without a second query or a race with concurrent event writers.
        """
        self._validate_token(operation_id, "operation identifier")
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("Invalid event cursor.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("Invalid reconnect page size.")
        with self.database.connect(purpose="control.operation.reconnect") as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    cursor.execute(
                        f"""SELECT operation_id, operation_type, state, submitted_at,
                                   progress_percent, result, error_code, error_message,
                                   error_retryable, request_context, version
                            FROM {self._operations} WHERE operation_id = %s""",
                        (operation_id,),
                    )
                    operation_row = cursor.fetchone()
                    if operation_row is None:
                        raise ControlOperationNotFound("Control operation was not found.")
                    cursor.execute(
                        f"""SELECT COALESCE(MAX(sequence), 0)
                            FROM {self._events} WHERE operation_id = %s""",
                        (operation_id,),
                    )
                    latest_sequence = cursor.fetchone()[0]
                    if after_sequence > latest_sequence:
                        raise ValueError("Reconnect cursor is ahead of the operation event stream.")
                    cursor.execute(
                        f"""SELECT e.event_id, e.sequence, e.event_type, e.occurred_at, e.payload
                            FROM {self._events} e
                            WHERE e.operation_id = %s AND e.sequence > %s
                            ORDER BY e.sequence ASC LIMIT %s""",
                        (operation_id, after_sequence, limit + 1),
                    )
                    event_rows = cursor.fetchall()
        return _operation(operation_row), tuple(_event(row) for row in event_rows)

    def list_operations(
        self, *, state: str | None = None, limit: int = 100,
    ) -> tuple[ControlOperation, ...]:
        if state is not None and state not in self._TRANSITIONS:
            raise ValueError("Invalid operation state filter.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("Operation page size must be between 1 and 1000.")
        with self.database.connect(purpose="control.operations.list") as connection:
            with connection.cursor() as cursor:
                if state is None:
                    cursor.execute(
                        f"""SELECT operation_id, operation_type, state, submitted_at,
                                   progress_percent, result, error_code, error_message,
                                   error_retryable, request_context, version
                            FROM {self._operations}
                            ORDER BY submitted_at DESC, operation_id DESC
                            LIMIT %s""",
                        (limit,),
                    )
                else:
                    cursor.execute(
                        f"""SELECT operation_id, operation_type, state, submitted_at,
                                   progress_percent, result, error_code, error_message,
                                   error_retryable, request_context, version
                            FROM {self._operations}
                            WHERE state = %s
                            ORDER BY submitted_at DESC, operation_id DESC
                            LIMIT %s""",
                        (state, limit),
                    )
                rows = cursor.fetchall()
        return tuple(_operation(row) for row in rows)

    @contextmanager
    def operation_exclusive_lock(self, operation_id: str):
        """Serialize tracked execution and recovery for one operation ID.

        The non-blocking session lock spans the command or resolver call, but no
        database transaction is held open while external work is performed.
        """

        self._validate_token(operation_id, "operation identifier")
        lock_key = f"frankenstein.control.operation:{self.database.settings.schema}:{operation_id}"
        with self.database.connect(purpose="control.operation.exclusive_lock") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_try_advisory_lock(hashtextextended(%s, 0))",
                    (lock_key,),
                )
                acquired = cursor.fetchone()[0]
            # Session-level advisory locks survive COMMIT. End the implicit
            # transaction opened by the acquisition SELECT before external work.
            connection.commit()
            if not acquired:
                raise ControlOperationConflict("Another worker is already executing or reconciling this operation.")
            def release_lock() -> None:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_unlock(hashtextextended(%s, 0))",
                        (lock_key,),
                    )
                    released = cursor.fetchone()[0]
                # Release the session lock and close the unlock SELECT transaction.
                connection.commit()
                if released is not True:
                    raise ControlStoreError("The operation-exclusive lock was not released cleanly.")

            try:
                yield
            except BaseException:
                # Preserve the handler/resolver exception. If unlock itself fails,
                # leaving the context closes the owning connection and PostgreSQL
                # releases its session-level advisory lock.
                try:
                    release_lock()
                except Exception:
                    pass
                raise
            else:
                release_lock()

    def transition_operation(
        self,
        operation_id: str,
        *,
        target_state: str,
        event_id: str,
        progress_percent: float | None = None,
        result: Mapping[str, Any] | None = None,
        error: ControlError | None = None,
        expected_version: int | None = None,
        event_payload: Mapping[str, Any] | None = None,
    ) -> ControlOperation:
        self._validate_token(operation_id, "operation identifier")
        self._validate_token(event_id, "control event identifier")
        if target_state not in self._TRANSITIONS:
            raise ValueError("Invalid target operation state.")
        if result is not None and not isinstance(result, Mapping):
            raise TypeError("Operation result must be a mapping.")
        normalized_event_payload: dict[str, Any] = {}
        if event_payload is not None and not isinstance(event_payload, Mapping):
            raise TypeError("Operation event payload must be a mapping.")
        if event_payload is not None:
            if {"from_state", "to_state", "progress_percent"} & set(event_payload):
                raise ValueError("Operation event payload cannot override lifecycle fields.")
            normalized_event_payload = _json_value(event_payload)
            json.dumps(normalized_event_payload, allow_nan=False)
        if expected_version is not None and (
            isinstance(expected_version, bool)
            or not isinstance(expected_version, int)
            or expected_version < 1
        ):
            raise ValueError("expected_version must be a positive integer.")
        if target_state == "failed" and not isinstance(error, ControlError):
            raise ValueError("Failed operations require a structured error.")
        if target_state != "failed" and error is not None:
            raise ValueError("Only failed operations may carry an error.")
        if target_state != "succeeded" and result:
            raise ValueError("Only succeeded operations may carry result data.")
        if progress_percent is not None and (
            isinstance(progress_percent, bool)
            or not isinstance(progress_percent, (int, float))
            or not 0 <= progress_percent <= 100
            or (isinstance(progress_percent, float) and not math.isfinite(progress_percent))
        ):
            raise ValueError("Operation progress must be between 0 and 100.")
        # Validate and normalize the complete result before acquiring a DB
        # connection, so malformed JSON never reaches persistence work.
        serialized_result = json.dumps(
            _json_value(result if result is not None else {}),
            allow_nan=False,
        )
        with self.database.connect(purpose="control.operation.transition") as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"""SELECT operation_id, operation_type, state, submitted_at,
                                   progress_percent, result, error_code, error_message,
                                   error_retryable, request_context, version
                            FROM {self._operations}
                            WHERE operation_id = %s FOR UPDATE""",
                        (operation_id,),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        raise ControlOperationNotFound("Control operation was not found.")
                    current = _operation(row)
                    version = row[10] if len(row) > 10 else row[9]
                    if expected_version is not None and expected_version != version:
                        raise ControlOperationConflict("Control operation version changed.")
                    if target_state not in self._TRANSITIONS[current.state]:
                        raise ControlOperationConflict("Invalid control operation state transition.")
                    if target_state == current.state and progress_percent is None:
                        raise ValueError("A running-state update requires progress_percent.")
                    if (
                        progress_percent is not None
                        and current.progress_percent is not None
                        and progress_percent < current.progress_percent
                    ):
                        raise ValueError("Operation progress cannot move backwards.")
                    if target_state == "succeeded":
                        progress_percent = 100.0
                    elif progress_percent is None:
                        progress_percent = current.progress_percent
                    cursor.execute(
                        f"""UPDATE {self._operations}
                            SET state = %s, progress_percent = %s, result = %s::jsonb,
                                error_code = %s, error_message = %s, error_retryable = %s,
                                updated_at = clock_timestamp(), version = version + 1
                            WHERE operation_id = %s""",
                        (target_state, progress_percent,
                         serialized_result,
                         error.code if error else None, error.message if error else None,
                         error.retryable if error else None, operation_id),
                    )
                    payload = {"from_state": current.state, "to_state": target_state}
                    if progress_percent is not None:
                        payload["progress_percent"] = progress_percent
                    if normalized_event_payload:
                        payload.update(normalized_event_payload)
                    event_type = (
                        "operation.progress"
                        if target_state == current.state
                        else f"operation.{target_state}"
                    )
                    self._append_event(
                        cursor, self._events, operation_id, event_id,
                        event_type, payload,
                    )
                    cursor.execute(
                        f"""SELECT operation_id, operation_type, state, submitted_at,
                                   progress_percent, result, error_code, error_message,
                                   error_retryable, request_context, version
                            FROM {self._operations} WHERE operation_id = %s""",
                        (operation_id,),
                    )
                    updated = _operation(cursor.fetchone())
        return updated

    def cancel_queued_operation(self, operation_id: str) -> ControlOperation:
        """Cancel a queued operation without interrupting active domain work.

        The per-operation lock serializes cancellation against tracked dispatch
        and reconciliation. Running operations are deliberately not cancellable
        through this generic state API because it cannot signal their owner.
        """
        self._validate_token(operation_id, "operation identifier")
        with self.operation_exclusive_lock(operation_id):
            current = self.get_operation(operation_id)
            if current.state != "queued":
                raise ControlOperationConflict(
                    "Only queued operations can be cancelled by the generic Control store."
                )
            return self.transition_operation(
                operation_id,
                target_state="cancelled",
                event_id=f"evt-{uuid4().hex}",
                expected_version=current.version,
                event_payload={"cancellation": "operator_requested"},
            )

    def append_event(
        self, operation_id: str, *, event_id: str, event_type: str,
        payload: Mapping[str, Any] | None = None,
    ) -> ControlEvent:
        self._validate_token(operation_id, "operation identifier")
        self._validate_token(event_id, "control event identifier")
        if not isinstance(event_type, str) or not re.fullmatch(r"[a-z][a-z0-9_.]{0,127}", event_type):
            raise ValueError("Invalid control event type.")
        if event_type in {
            "operation.queued", "operation.running", "operation.progress",
            "operation.succeeded", "operation.failed", "operation.cancelled",
        }:
            raise ValueError("Lifecycle events must be written through operation state transitions.")
        event_payload = {} if payload is None else payload
        if not isinstance(event_payload, Mapping):
            raise TypeError("Event payload must be a mapping.")
        normalized_event_payload = _json_value(event_payload)
        json.dumps(normalized_event_payload, allow_nan=False)
        with self.database.connect(purpose="control.event.append") as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"SELECT state FROM {self._operations} WHERE operation_id = %s FOR UPDATE",
                        (operation_id,),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        raise ControlOperationNotFound("Control operation was not found.")
                    if row[0] in {"succeeded", "failed", "cancelled"}:
                        raise ControlOperationConflict("Terminal operations cannot receive new events.")
                    return self._append_event(
                        cursor, self._events, operation_id, event_id,
                        event_type, normalized_event_payload,
                    )

    def list_events(
        self, operation_id: str, *, after_sequence: int = 0, limit: int = 100,
    ) -> tuple[ControlEvent, ...]:
        self._validate_token(operation_id, "operation identifier")
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("Invalid event cursor.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("Invalid event page size.")
        with self.database.connect(purpose="control.events.read") as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                    cursor.execute(
                        f"SELECT 1 FROM {self._operations} WHERE operation_id = %s",
                        (operation_id,),
                    )
                    if cursor.fetchone() is None:
                        raise ControlOperationNotFound("Control operation was not found.")
                    cursor.execute(
                        f"SELECT COALESCE(MAX(sequence), 0) FROM {self._events} WHERE operation_id = %s",
                        (operation_id,),
                    )
                    latest_sequence = cursor.fetchone()[0]
                    if after_sequence > latest_sequence:
                        raise ValueError("Event cursor is ahead of the operation event stream.")
                    cursor.execute(
                        f"""SELECT e.event_id, e.sequence, e.event_type, e.occurred_at, e.payload
                            FROM {self._events} e
                            WHERE e.operation_id = %s AND e.sequence > %s
                            ORDER BY e.sequence ASC LIMIT %s""",
                        (operation_id, after_sequence, limit),
                    )
                    rows = cursor.fetchall()
        return tuple(_event(row) for row in rows)
