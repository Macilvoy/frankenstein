"""Durable outbox for detached Windows supervisor terminal acknowledgements."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from core.orchestrator.database import DatabaseRuntime


class SupervisorAckOutboxError(RuntimeError):
    """A supervisor acknowledgement intent cannot be persisted safely."""


@dataclass(frozen=True, slots=True)
class PendingSupervisorAck:
    execution_id: str
    task_id: str
    attempt_id: str
    harness_id: str
    root_id: str
    endpoint_id: str
    supervisor_pid: int
    state: str
    created_at: datetime


class PostgresSupervisorAckOutbox:
    """Persist reconnect identity before task finalization and remote ACK.

    No capability, credential, output, or command material is stored here.
    The DPAPI-protected root capability remains the only source of the IPC
    secret. A consumer must revalidate terminal task/attempt state before ACK.
    """

    def __init__(self, database: DatabaseRuntime) -> None:
        if not isinstance(database, DatabaseRuntime):
            raise TypeError("database must be a DatabaseRuntime")
        schema = database.settings.schema
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid PostgreSQL schema identifier.")
        self.database = database
        self._prefix = '"' + schema + '".'

    def record_pending(self, *, task_id: str, attempt_id: str) -> PendingSupervisorAck:
        try:
            task_uuid, attempt_uuid = UUID(str(task_id)), UUID(str(attempt_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("Task and attempt IDs must be UUIDs.") from exc
        tasks = self._prefix + "frank_tasks"
        attempts = self._prefix + "frank_execution_attempts"
        outbox = self._prefix + "frank_supervisor_terminal_ack_outbox"
        with self.database.connect(purpose="supervisor.terminal_ack") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT t.status, t.current_attempt_id, a.status,
                               a.harness_id, a.metadata->>'harness_execution_id',
                               COALESCE(a.metadata->>'native_root_id', a.metadata->>'supervisor_root_id'),
                               COALESCE(a.metadata->>'native_endpoint_id', a.metadata->>'supervisor_endpoint_id'),
                               COALESCE(a.metadata->>'native_process_id', a.metadata->>'supervisor_pid')
                        FROM {tasks} t JOIN {attempts} a ON a.task_id=t.id
                        WHERE t.id=%s AND a.id=%s
                        FOR UPDATE OF t, a""",
                    (str(task_uuid), str(attempt_uuid)),
                )
                row = cursor.fetchone()
                if row is None or str(row[1]) != str(attempt_uuid):
                    raise SupervisorAckOutboxError("Task/attempt is not the current persisted execution.")
                task_status, _, attempt_status, harness_id, execution_id, root_id, endpoint_id, pid = row
                if task_status not in {"executing", "completed", "failed", "cancelled", "waiting"}:
                    raise SupervisorAckOutboxError("Task is not in a valid terminalization state.")
                if attempt_status not in {"succeeded", "failed", "interrupted", "cancelled"}:
                    raise SupervisorAckOutboxError("Attempt is not terminal.")
                if (not execution_id or len(execution_id) > 128 or not harness_id
                        or not root_id or len(root_id) > 128
                        or not isinstance(endpoint_id, str) or not re.fullmatch(r"[0-9a-f]{32}", endpoint_id)
                        or not str(pid).isdigit() or int(pid) <= 0):
                    raise SupervisorAckOutboxError("Persisted detached supervisor reconnect identity is incomplete.")
                cursor.execute(
                    f"""INSERT INTO {outbox}
                        (execution_id, task_id, attempt_id, harness_id, root_id,
                         endpoint_id, supervisor_pid)
                        VALUES (%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT (execution_id) DO NOTHING""",
                    (execution_id, str(task_uuid), str(attempt_uuid), harness_id,
                     root_id, endpoint_id, int(pid)),
                )
                cursor.execute(
                    f"""SELECT execution_id, task_id, attempt_id, harness_id,
                               root_id, endpoint_id, supervisor_pid, state, created_at
                        FROM {outbox} WHERE execution_id=%s""",
                    (execution_id,),
                )
                saved = cursor.fetchone()
                expected = (execution_id, str(task_uuid), str(attempt_uuid), harness_id,
                            root_id, endpoint_id, int(pid))
                if saved is None or tuple(str(v) for v in saved[:7]) != tuple(str(v) for v in expected):
                    raise SupervisorAckOutboxError("Conflicting supervisor ACK intent exists.")
                return PendingSupervisorAck(
                    execution_id=saved[0], task_id=str(saved[1]), attempt_id=str(saved[2]),
                    harness_id=saved[3], root_id=saved[4], endpoint_id=saved[5].strip(),
                    supervisor_pid=saved[6], state=saved[7], created_at=saved[8],
                )

    def is_task_attempt_terminal(self, item: PendingSupervisorAck) -> bool:
        """Recheck current task/attempt identity and finalized state before ACK."""
        if not isinstance(item, PendingSupervisorAck):
            raise TypeError("item must be a PendingSupervisorAck")
        tasks = self._prefix + "frank_tasks"
        attempts = self._prefix + "frank_execution_attempts"
        with self.database.connect(purpose="supervisor.terminal_ack") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT t.status, t.current_attempt_id, a.status,
                               a.harness_id, a.metadata->>'harness_execution_id',
                               COALESCE(a.metadata->>'native_root_id', a.metadata->>'supervisor_root_id'),
                               COALESCE(a.metadata->>'native_endpoint_id', a.metadata->>'supervisor_endpoint_id'),
                               COALESCE(a.metadata->>'native_process_id', a.metadata->>'supervisor_pid')
                        FROM {tasks} t JOIN {attempts} a ON a.task_id=t.id
                        WHERE t.id=%s AND a.id=%s""",
                    (item.task_id, item.attempt_id),
                )
                row = cursor.fetchone()
        if row is None:
            return False
        task_status, current_attempt, attempt_status, harness_id, execution_id, root_id, endpoint_id, pid = row
        return bool(
            str(current_attempt) == item.attempt_id
            and task_status in {"completed", "failed", "cancelled", "waiting"}
            and attempt_status in {"succeeded", "failed", "interrupted", "cancelled"}
            and harness_id == item.harness_id
            and execution_id == item.execution_id
            and root_id == item.root_id
            and isinstance(endpoint_id, str) and endpoint_id.strip() == item.endpoint_id
            and str(pid) == str(item.supervisor_pid)
        )

    def list_pending(self, *, limit: int = 100) -> tuple[PendingSupervisorAck, ...]:
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000")
        outbox = self._prefix + "frank_supervisor_terminal_ack_outbox"
        with self.database.connect(purpose="supervisor.terminal_ack") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT execution_id, task_id, attempt_id, harness_id,
                               root_id, endpoint_id, supervisor_pid, state, created_at
                        FROM {outbox} WHERE state='pending'
                        ORDER BY created_at, execution_id LIMIT %s""",
                    (limit,),
                )
                return tuple(PendingSupervisorAck(
                    execution_id=row[0], task_id=str(row[1]), attempt_id=str(row[2]),
                    harness_id=row[3], root_id=row[4], endpoint_id=row[5].strip(),
                    supervisor_pid=row[6], state=row[7], created_at=row[8],
                ) for row in cursor.fetchall())

    def mark_acknowledged(self, execution_id: str) -> bool:
        if not isinstance(execution_id, str) or not execution_id or len(execution_id) > 128:
            raise ValueError("Invalid execution ID.")
        outbox = self._prefix + "frank_supervisor_terminal_ack_outbox"
        with self.database.connect(purpose="supervisor.terminal_ack") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""UPDATE {outbox}
                        SET state='acknowledged', acknowledged_at=clock_timestamp()
                        WHERE execution_id=%s AND state='pending'""",
                    (execution_id,),
                )
                if cursor.rowcount == 1:
                    return True
                cursor.execute(
                    f"SELECT state FROM {outbox} WHERE execution_id=%s",
                    (execution_id,),
                )
                row = cursor.fetchone()
                return bool(row and row[0] == "acknowledged")


class PostgresSupervisorCompletionStore:
    """Windows-provider implementation of the generic execution completion store."""

    def __init__(self, database: DatabaseRuntime) -> None:
        self._outbox = PostgresSupervisorAckOutbox(database)
        from integrations.windows_supervisor_reconciliation import (
            PostgresSupervisorReconciliationStore,
        )

        self._reconciliation = PostgresSupervisorReconciliationStore(database)

    def persist_intent(self, task_id: str, attempt_id: str) -> bool:
        self._outbox.record_pending(task_id=task_id, attempt_id=attempt_id)
        return True

    def has_terminal_ack(
        self, *, execution_id: str, task_id: str, attempt_id: str
    ) -> bool:
        return self._reconciliation.has_terminal_ack(
            execution_id=execution_id,
            task_id=task_id,
            attempt_id=attempt_id,
        )

    def mark_acknowledged(self, execution_id: str) -> bool:
        return self._outbox.mark_acknowledged(execution_id)
