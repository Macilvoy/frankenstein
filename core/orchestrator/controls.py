"""Durable cooperative pause, resume and cancellation controls."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Literal
from uuid import UUID, uuid4

from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.models import AttemptStatus, TaskStatus
from core.orchestrator.workers import WorkerLease


ControlAction = Literal["pause", "cancel"]


class TaskControlError(RuntimeError):
    """A task control operation could not be completed."""


@dataclass(frozen=True, slots=True)
class PendingTaskControl:
    task_id: UUID
    action: ControlAction
    requested_by: str
    requested_at: datetime


class TaskControlService:
    _project_authorization: Any | None = None

    """Coordinates durable controls with the worker holding the lease.

    Controls are requests, not process-kill commands. A worker acknowledges
    them at a safe checkpoint using apply_worker_control().
    """

    def __init__(self, database: DatabaseRuntime, *, project_authorization_resolver: Any | None = None) -> None:
        self.database = database
        if project_authorization_resolver is not None and not callable(
            getattr(project_authorization_resolver, "authorize_request", None)
        ):
            raise TypeError("project_authorization_resolver must authorize TaskRequest values")
        self._project_authorization = project_authorization_resolver
        schema = database.settings.schema
        if not isinstance(schema, str) or not re.fullmatch(
            r"[a-z_][a-z0-9_]{0,62}", schema
        ):
            raise ValueError("Invalid PostgreSQL schema identifier.")
        self._schema = '"' + schema + '"'

    def _authorize_task_id(self, task_id: UUID | str) -> None:
        if self._project_authorization is None:
            return
        tasks = self._table("frank_tasks")
        with self.database.connect(purpose="control.project.authorize") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT request FROM {tasks} WHERE id = %s",
                    (str(task_id),),
                )
                row = cursor.fetchone()
        if row is None:
            raise TaskControlError("Task does not exist")
        value = row[0]
        if isinstance(value, str):
            value = json.loads(value)
        from core.orchestrator.repositories import _request_from_json
        try:
            self._project_authorization.authorize_request(_request_from_json(value))
        except Exception as exc:
            raise TaskControlError(
                f"Project authorization failed: {type(exc).__name__}"
            ) from exc

    def _table(self, name: str) -> str:
        allowed = {
            "frank_tasks",
            "frank_task_events",
            "frank_worker_leases",
            "frank_task_controls",
            "frank_execution_attempts",
        }
        if name not in allowed:
            raise ValueError("Unknown control table.")
        return f"{self._schema}.{name}"

    @staticmethod
    def _actor(value: str) -> str:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("Invalid control actor.")
        return value

    def _event(
        self,
        cursor,
        *,
        task_id: UUID,
        event_type: str,
        actor: str,
        from_status: str,
        to_status: str,
        payload: dict,
        occurred_at: datetime,
    ) -> None:
        events = self._table("frank_task_events")
        cursor.execute(
            f"""
            SELECT COALESCE(MAX(sequence), 0) + 1
            FROM {events}
            WHERE task_id = %s
            """,
            (str(task_id),),
        )
        sequence = cursor.fetchone()[0]
        cursor.execute(
            f"""
            INSERT INTO {events} (
                id, task_id, sequence, event_type, actor,
                from_status, to_status, payload, occurred_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, CURRENT_TIMESTAMP)
            """,
            (
                str(uuid4()), str(task_id), sequence, event_type, actor,
                from_status, to_status,
                json.dumps(payload, allow_nan=False),
            ),
        )

    def request(
        self,
        task_id: UUID | str,
        action: ControlAction,
        *,
        requested_by: str = "user",
    ) -> PendingTaskControl:
        """Request pause or cancellation; cancellation cannot be downgraded."""
        if self._project_authorization is not None:
            self._authorize_task_id(task_id)
        if action not in ("pause", "cancel"):
            raise ValueError("Control action must be pause or cancel.")
        actor = self._actor(requested_by)
        tasks = self._table("frank_tasks")
        leases = self._table("frank_worker_leases")
        controls = self._table("frank_task_controls")
        task_uuid = UUID(str(task_id))

        with self.database.connect(purpose="task.control.request") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT status FROM {tasks}
                    WHERE id = %s FOR UPDATE
                    """,
                    (str(task_uuid),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise TaskControlError("Task does not exist.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise TaskControlError(
                        "Pause and cancellation requests require an executing task."
                    )

                cursor.execute(
                    f"""
                    SELECT lease_token FROM {leases}
                    WHERE task_id = %s AND expires_at > CURRENT_TIMESTAMP
                    FOR UPDATE
                    """,
                    (str(task_uuid),),
                )
                if cursor.fetchone() is None:
                    raise TaskControlError("Task has no active worker lease.")

                cursor.execute(
                    f"""
                    SELECT action, requested_by, requested_at
                    FROM {controls}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_uuid),),
                )
                existing = cursor.fetchone()

                if existing is None:
                    effective_action = action
                    effective_actor = actor
                    cursor.execute(
                        f"""
                        INSERT INTO {controls}
                            (task_id, action, requested_by, requested_at)
                        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                        RETURNING requested_at
                        """,
                        (str(task_uuid), effective_action, effective_actor),
                    )
                    inserted = cursor.fetchone()
                    if inserted is None:
                        raise TaskControlError(
                            "Database did not return the control request timestamp."
                        )
                    effective_time = inserted[0]
                else:
                    existing_action, existing_actor, existing_time = existing
                    if existing_action == "cancel":
                        effective_action = "cancel"
                        effective_actor = existing_actor
                        effective_time = existing_time
                    elif action == "cancel":
                        effective_action = "cancel"
                        effective_actor = actor
                        cursor.execute(
                            f"""
                            UPDATE {controls}
                            SET action = %s, requested_by = %s,
                                requested_at = CURRENT_TIMESTAMP
                            WHERE task_id = %s
                            RETURNING requested_at
                            """,
                            (effective_action, effective_actor, str(task_uuid)),
                        )
                        updated = cursor.fetchone()
                        if updated is None:
                            raise TaskControlError(
                                "Database did not return the updated control timestamp."
                            )
                        effective_time = updated[0]
                    else:
                        effective_action = "pause"
                        effective_actor = existing_actor
                        effective_time = existing_time

                self._event(
                    cursor,
                    task_id=task_uuid,
                    event_type=f"task.{action}_requested",
                    actor=actor,
                    from_status=TaskStatus.EXECUTING.value,
                    to_status=TaskStatus.EXECUTING.value,
                    payload={
                        "control": action,
                        "effective_control": effective_action,
                    },
                    occurred_at=None,
                )

        return PendingTaskControl(
            task_uuid, effective_action, effective_actor, effective_time
        )

    def get_pending_control(
        self, lease: WorkerLease
    ) -> PendingTaskControl | None:
        """Read a control request only for the current lease owner."""
        if self._project_authorization is not None:
            self._authorize_task_id(lease.task_id)
        controls = self._table("frank_task_controls")
        leases = self._table("frank_worker_leases")

        with self.database.connect(purpose="task.control.poll") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT c.action, c.requested_by, c.requested_at
                    FROM {controls} AS c
                    JOIN {leases} AS l ON l.task_id = c.task_id
                    WHERE c.task_id = %s
                      AND l.worker_id = %s
                      AND l.lease_token = %s
                      AND l.expires_at > CURRENT_TIMESTAMP
                    """,
                    (
                        str(lease.task_id), lease.worker_id,
                        str(lease.token),
                    ),
                )
                row = cursor.fetchone()

        if row is None:
            return None
        return PendingTaskControl(
            lease.task_id, row[0], row[1], row[2]
        )

    def apply_worker_control(
        self, lease: WorkerLease
    ) -> TaskStatus | None:
        """Apply a pending control only after the current attempt is terminal."""
        if self._project_authorization is not None:
            self._authorize_task_id(lease.task_id)
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        controls = self._table("frank_task_controls")

        terminal_attempts = {
            AttemptStatus.SUCCEEDED.value,
            AttemptStatus.FAILED.value,
            AttemptStatus.INTERRUPTED.value,
            AttemptStatus.CANCELLED.value,
        }

        with self.database.connect(purpose="task.control.acknowledge") as connection:
            with connection.cursor() as cursor:
                # Lock order: task -> attempt -> lease -> control.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None

                current_status, version, attempt_id = task_row
                if current_status != TaskStatus.EXECUTING.value:
                    return None

                # The task lock serializes control requests. Check existence
                # before requiring a terminal attempt, preserving the
                # no-pending-control -> None contract.
                cursor.execute(
                    f"""
                    SELECT 1 FROM {controls}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is None:
                    return None

                if attempt_id is None:
                    raise TaskControlError(
                        "Cannot acknowledge a control without a current execution attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise TaskControlError(
                        "The task's current execution attempt does not exist."
                    )

                attempt_status = attempt_row[0]
                if attempt_status not in terminal_attempts:
                    raise TaskControlError(
                        "Cannot acknowledge a control while the current execution "
                        f"attempt is {attempt_status!r}; a terminal attempt is required."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > CURRENT_TIMESTAMP
                    FROM {leases}
                    WHERE task_id = %s FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    return None
                if (
                    lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    return None

                cursor.execute(
                    f"""
                    SELECT action FROM {controls}
                    WHERE task_id = %s FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                control_row = cursor.fetchone()
                if control_row is None:
                    return None

                action = control_row[0]
                if action not in ("pause", "cancel"):
                    raise TaskControlError("Stored task control has an invalid action.")

                target = (
                    TaskStatus.WAITING if action == "pause"
                    else TaskStatus.CANCELLED
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND version = %s
                    """,
                    (target.value, str(lease.task_id), version),
                )
                if cursor.rowcount != 1:
                    raise TaskControlError("Concurrent task update detected.")

                self._event(
                    cursor,
                    task_id=lease.task_id,
                    event_type=f"task.{action}_acknowledged",
                    actor=lease.worker_id,
                    from_status=TaskStatus.EXECUTING.value,
                    to_status=target.value,
                    payload={
                        "worker_acknowledged": True,
                        "attempt_id": str(attempt_id),
                        "attempt_status": attempt_status,
                    },
                    occurred_at=None,
                )

                cursor.execute(
                    f"DELETE FROM {controls} WHERE task_id = %s",
                    (str(lease.task_id),),
                )
                if cursor.rowcount != 1:
                    raise TaskControlError(
                        "Pending control disappeared during acknowledgement."
                    )

                if action == "cancel":
                    cursor.execute(
                        f"""
                        DELETE FROM {leases}
                        WHERE task_id = %s
                          AND worker_id = %s
                          AND lease_token = %s
                          AND expires_at > CURRENT_TIMESTAMP
                        """,
                        (
                            str(lease.task_id),
                            lease.worker_id,
                            str(lease.token),
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise TaskControlError(
                            "Worker lease changed during cancellation acknowledgement."
                        )

        return target

    def resume(
        self,
        task_id: UUID | str,
        *,
        resumed_by: str = "user",
    ) -> None:
        """Resume a cooperatively paused worker holding its original lease."""
        if self._project_authorization is not None:
            self._authorize_task_id(task_id)
        actor = self._actor(resumed_by)
        task_uuid = UUID(str(task_id))
        tasks = self._table("frank_tasks")
        leases = self._table("frank_worker_leases")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="task.resume") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT status, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(task_uuid),),
                )
                row = cursor.fetchone()
                if row is None:
                    raise TaskControlError("Task does not exist.")
                if row[0] != TaskStatus.WAITING.value:
                    raise TaskControlError("Only paused WAITING tasks can resume.")

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {leases}
                    WHERE task_id = %s AND expires_at > CURRENT_TIMESTAMP
                    FOR UPDATE
                    """,
                    (str(task_uuid),),
                )
                if cursor.fetchone() is None:
                    raise TaskControlError(
                        "The original worker lease has expired. "
                        "Recovery is required before resuming."
                    )

                cursor.execute(
                    f"""
                    SELECT action
                    FROM {controls}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_uuid),),
                )
                pending = cursor.fetchone()
                if pending is not None:
                    raise TaskControlError(
                        "A control request is still pending acknowledgement."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.EXECUTING.value,
                        str(task_uuid), row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise TaskControlError("Concurrent task update detected.")

                self._event(
                    cursor,
                    task_id=task_uuid,
                    event_type="task.resumed",
                    actor=actor,
                    from_status=TaskStatus.WAITING.value,
                    to_status=TaskStatus.EXECUTING.value,
                    payload={"original_worker_retained": True},
                    occurred_at=None,
                )
