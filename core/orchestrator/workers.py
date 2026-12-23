"""PostgreSQL-backed worker coordination and expiring task leases."""

from __future__ import annotations
import json

import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable
from uuid import UUID, uuid4

from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.models import AttemptStatus, ExecutionAttempt, TaskRecord, TaskStatus
from core.orchestrator.repositories import _attempt_from_row, _event_from_row, _request_from_json, _task_from_row
from core.policies.authorization import (
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationOutcome,
    AuthorizationPolicyEvaluator,
    evaluate_authorization,
    validate_no_sensitive_data,
    verify_approval_for_dispatch,
    verify_recovery_authorization,
)


class WorkerCoordinationError(RuntimeError):
    """Worker coordination failure."""


class LeaseLostError(WorkerCoordinationError):
    """The worker no longer owns the task lease."""


@dataclass(frozen=True, slots=True)
class WorkerLease:
    task_id: UUID
    worker_id: str
    token: UUID
    leased_at: datetime
    heartbeat_at: datetime
    expires_at: datetime


class WorkerCoordinator:
    """Coordinates exclusive task ownership using PostgreSQL row locks."""

    _project_authorization: Any | None = None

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

    def _authorize_task_id(self, cursor, task_id: UUID | str) -> None:
        """Lock and authorize the persisted task within the caller's transaction."""
        if self._project_authorization is None:
            return
        tasks = self._table("frank_tasks")
        cursor.execute(
            f"SELECT request FROM {tasks} WHERE id = %s FOR UPDATE",
            (str(task_id),),
        )
        row = cursor.fetchone()
        if row is None:
            raise WorkerCoordinationError("Task does not exist")
        value = row[0]
        if isinstance(value, str):
            value = json.loads(value)
        try:
            self._project_authorization.authorize_request(_request_from_json(value))
        except Exception as exc:
            raise WorkerCoordinationError(
                f"Project authorization failed: {type(exc).__name__}"
            ) from exc

    def _require_scoped_worker_operation(self, operation: str) -> None:
        if self._project_authorization is not None:
            raise WorkerCoordinationError(
                f"{operation} requires explicit project scope; broad worker operations are disabled"
            )

    def _table(self, name: str) -> str:
        allowed = {
            "frank_tasks",
            "frank_task_events",
            "frank_worker_leases",
            "frank_execution_attempts",
            "frank_task_controls",
        }
        if name not in allowed:
            raise ValueError("Unknown worker table.")
        return f"{self._schema}.{name}"

    @staticmethod
    def _validate_worker(worker_id: str) -> None:
        if (
            not isinstance(worker_id, str)
            or not worker_id.strip()
            or len(worker_id) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in worker_id)
        ):
            raise ValueError("Invalid worker ID.")

    @staticmethod
    def _validate_duration(seconds: int) -> None:
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            raise ValueError("Lease duration must be an integer.")
        if not 5 <= seconds <= 3600:
            raise ValueError("Lease duration must be between 5 and 3600 seconds.")

    def claim_ready_task(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
    ) -> WorkerLease | None:
        """Atomically claim the oldest READY task and record its event."""
        self._require_scoped_worker_operation("claim_ready_task")
        self._validate_worker(worker_id)
        self._validate_duration(lease_seconds)

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        token = uuid4()

        with self.database.connect(purpose="worker.claim") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT id, status
                    FROM {tasks}
                    WHERE status = %s
                      AND (available_at IS NULL OR available_at <= clock_timestamp())
                    ORDER BY created_at ASC, id ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                    """,
                    (TaskStatus.READY.value,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None

                task_id = UUID(str(row[0]))
                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (
                        str(task_id), worker_id, str(token),
                        lease_seconds,
                    ),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the created lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        available_at = NULL,
                        version = version + 1,
                        updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (
                        TaskStatus.EXECUTING.value,
                        str(task_id),
                        TaskStatus.READY.value,
                    ),
                )
                updated = cursor.fetchone()
                if updated is None:
                    raise WorkerCoordinationError(
                        "Task changed while being claimed."
                    )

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
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence,
                        "worker.task_claimed", worker_id,
                        TaskStatus.READY.value,
                        TaskStatus.EXECUTING.value,
                        '{"lease_created": true}',
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def peek_ready_task(self) -> TaskRecord | None:
        """Identify the oldest READY task without acquiring a lease."""
        self._require_scoped_worker_operation("peek_ready_task")
        tasks = self._table("frank_tasks")
        with self.database.connect(purpose="worker.peek") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT id, request, status, created_at, updated_at,
                           version, parent_task_id, attempt_count,
                           current_attempt_id
                    FROM {tasks}
                    WHERE status = %s
                      AND (available_at IS NULL OR available_at <= clock_timestamp())
                    ORDER BY created_at ASC, id ASC
                    LIMIT 1
                    """,
                    (TaskStatus.READY.value,),
                )
                row = cursor.fetchone()
                if row is None:
                    return None
                return _task_from_row(row)

    def claim_authorized_task(
        self,
        worker_id: str,
        *,
        task_id: UUID | str,
        expected_version: int,
        expected_requirements: tuple[str, ...],
        decision: AuthorizationDecision,
        evaluator: AuthorizationPolicyEvaluator,
        auth_context_builder: Callable[
            [TaskRecord, ExecutionAttempt | None], AuthorizationContext
        ],
        lease_seconds: int = 60,
    ) -> WorkerLease | None:
        """Atomically revalidate task, version, and authorization, then claim lease."""
        if self._project_authorization is not None:
            if task_id is None:
                self._require_scoped_worker_operation("claim_authorized_task")
        self._validate_worker(worker_id)
        self._validate_duration(lease_seconds)
        if not isinstance(decision, AuthorizationDecision):
            raise TypeError("decision must be an AuthorizationDecision.")
        if decision.outcome not in (
            AuthorizationOutcome.SATISFIED,
            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
        ):
            return None

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        token = uuid4()

        with self.database.connect(purpose="worker.claim.authorized") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                # Lock order: task -> attempt -> lease.
                cursor.execute(
                    f"""
                    SELECT id, request, status, created_at, updated_at,
                           version, parent_task_id, attempt_count,
                           current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                row = cursor.fetchone()
                if row is None:
                    return None

                current = _task_from_row(row)
                if (
                    current.status != TaskStatus.READY
                    or current.version != expected_version
                    or current.request.authorization_requirements != expected_requirements
                ):
                    return None

                current_attempt: ExecutionAttempt | None = None
                if current.current_attempt_id is not None:
                    cursor.execute(
                        f"""
                        SELECT id, task_id, status, role_id, harness_id,
                               model_id, started_at, finished_at,
                               failure_category, metadata
                        FROM {attempts}
                        WHERE id = %s AND task_id = %s
                        FOR UPDATE
                        """,
                        (str(current.current_attempt_id), str(task_id)),
                    )
                    attempt_row = cursor.fetchone()
                    if attempt_row is None:
                        return None
                    current_attempt = _attempt_from_row(attempt_row)
                    if current_attempt.status != AttemptStatus.QUEUED:
                        return None
                    if (current_attempt.metadata or {}).get("dispatch_state"):
                        return None

                cursor.execute(
                    f"SELECT 1 FROM {leases} WHERE task_id = %s FOR UPDATE",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT id, task_id, sequence, event_type, actor,
                           from_status, to_status, payload, occurred_at
                    FROM {events}
                    WHERE task_id = %s
                    ORDER BY sequence ASC
                    """,
                    (str(task_id),),
                )
                task_events = tuple(_event_from_row(erow) for erow in cursor.fetchall())

                auth_context = auth_context_builder(current, current_attempt)
                rechecked = evaluate_authorization(evaluator, auth_context)
                if rechecked.outcome not in (
                    AuthorizationOutcome.SATISFIED,
                    AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                ):
                    return None
                if rechecked.policy_context_fingerprint != decision.policy_context_fingerprint:
                    return None

                if rechecked.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                    approved, _ = verify_approval_for_dispatch(
                        task_events,
                        requirements=current.request.authorization_requirements,
                        policy_context_fingerprint=rechecked.policy_context_fingerprint,
                    )
                    if not approved:
                        return None

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (
                        str(task_id),
                        worker_id,
                        str(token),
                        lease_seconds,
                    ),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the created lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        available_at = NULL,
                        version = version + 1,
                        updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s AND version = %s
                    RETURNING version
                    """,
                    (
                        TaskStatus.EXECUTING.value,
                        str(task_id),
                        TaskStatus.READY.value,
                        expected_version,
                    ),
                )
                updated = cursor.fetchone()
                if updated is None:
                    raise WorkerCoordinationError(
                        "Task changed while being claimed."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                claim_payload = {
                    "lease_created": True,
                    "authorization_outcome": rechecked.outcome.value,
                    "policy_context_fingerprint": rechecked.policy_context_fingerprint,
                    "requirements": list(current.request.authorization_requirements),
                    "policy_reference": rechecked.policy_reference,
                }
                validate_no_sensitive_data(claim_payload, context_label="claim event")

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(task_id),
                        sequence,
                        "worker.task_claimed",
                        worker_id,
                        TaskStatus.READY.value,
                        TaskStatus.EXECUTING.value,
                        json.dumps(claim_payload, allow_nan=False),
                    ),
                )

        return WorkerLease(
            task_id=UUID(str(task_id)),
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def heartbeat(
        self,
        lease: WorkerLease,
        *,
        lease_seconds: int = 60,
    ) -> WorkerLease:
        """Extend an unexpired lease owned by this worker."""
        self._validate_worker(lease.worker_id)
        self._validate_duration(lease_seconds)

        leases = self._table("frank_worker_leases")

        with self.database.connect(purpose="worker.heartbeat") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    UPDATE {leases}
                    SET heartbeat_at = clock_timestamp(),
                        expires_at = clock_timestamp() + (%s * INTERVAL '1 second')
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                      AND expires_at > clock_timestamp()
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (
                        lease_seconds,
                        str(lease.task_id), lease.worker_id,
                        str(lease.token),
                    ),
                )
                row = cursor.fetchone()

        if row is None:
            raise LeaseLostError(
                f"Worker {lease.worker_id!r} no longer owns task {lease.task_id}."
            )

        return WorkerLease(
            task_id=lease.task_id,
            worker_id=lease.worker_id,
            token=lease.token,
            leased_at=row[0],
            heartbeat_at=row[1],
            expires_at=row[2],
        )

    def release(self, lease: WorkerLease) -> bool:
        """Release an owned lease only when its task is not executing.

        Active executions retain their lease until terminal finalization
        or an explicit recovery handoff.
        """
        tasks = self._table("frank_tasks")
        leases = self._table("frank_worker_leases")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return False

                if task_row[0] == TaskStatus.EXECUTING.value:
                    return False

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                      AND expires_at > clock_timestamp()
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                return cursor.rowcount == 1

    def peek_recoverable_task(self, task_id: UUID | str | None = None) -> TaskRecord | None:
        """Read a recoverable native execution candidate without taking a lease."""
        if self._project_authorization is not None:
            if task_id is None:
                self._require_scoped_worker_operation("peek_recoverable_task")
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        controls = self._table("frank_task_controls")
        target = UUID(str(task_id)) if task_id is not None else None
        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                if self._project_authorization is not None:
                    self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""SELECT t.id, t.request, t.status, t.created_at, t.updated_at,
                               t.version, t.parent_task_id, t.attempt_count, t.current_attempt_id
                        FROM {tasks} t JOIN {attempts} a
                          ON a.id=t.current_attempt_id AND a.task_id=t.id
                        WHERE ((a.status=%s AND t.status IN (%s,%s)
                                AND COALESCE(a.metadata->>'recovery_blocked','false') <> 'true')
                           OR (t.status=%s AND a.status IN (%s,%s,%s,%s)
                               AND NULLIF(a.metadata->>'last_reconciled_at','') IS NOT NULL
                               AND a.metadata->>'last_native_status'=a.status))
                          AND a.metadata->>'dispatch_state'='started'
                          AND NULLIF(a.metadata->>'harness_execution_id','') IS NOT NULL
                          AND (
                              (
                                  a.harness_id='codex'
                                  AND NULLIF(a.metadata->>'native_process_id','') IS NOT NULL
                                  AND NULLIF(a.metadata->>'native_manifest_path','') IS NOT NULL
                                  AND NULLIF(a.metadata->>'native_session_id','') IS NOT NULL
                              )
                              OR (
                                  a.status='running'
                                  AND a.harness_id IN ('hermes','omp')
                                  AND a.metadata->>'native_dispatch_mode'='detached_windows_supervisor'
                                  AND NULLIF(a.metadata->>'supervisor_root_id','') IS NOT NULL
                                  AND a.metadata->>'supervisor_endpoint_id' ~ '^[0-9a-f]{{32}}
                                  AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{{0,9}}
                                  AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id','') IS NOT NULL)
                              )
                          )
                          AND (%s::uuid IS NULL OR t.id=%s)
                          AND NOT EXISTS (SELECT 1 FROM {leases} l WHERE l.task_id=t.id AND l.expires_at>clock_timestamp())
                          AND NOT EXISTS (SELECT 1 FROM {controls} c WHERE c.task_id=t.id)
                        ORDER BY t.updated_at ASC,t.id ASC LIMIT 1""",
                    ("running",TaskStatus.WAITING.value,TaskStatus.EXECUTING.value,
                     TaskStatus.EXECUTING.value,"succeeded","failed","cancelled","interrupted",
                     str(target) if target else None,str(target) if target else None),
                )
                row=cursor.fetchone()
        return _task_from_row(row) if row is not None else None

    def claim_recoverable_task(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        task_id: UUID | str | None = None,
        expected_attempt_id: UUID | str | None = None,
        expected_task_version: int | None = None,
        expected_requirements: tuple[str, ...] | None = None,
        policy_context_fingerprint: str | None = None,
        authorization_decision: AuthorizationDecision | None = None,
    ) -> WorkerLease | None:
        """Reclaim an existing execution after atomic authorization verification."""
        if self._project_authorization is not None:
            if task_id is None:
                self._require_scoped_worker_operation("claim_recoverable_task")
        self._validate_worker(worker_id)
        self._validate_duration(lease_seconds)

        target_task_uuid = UUID(str(task_id)) if task_id is not None else None

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        controls = self._table("frank_task_controls")

        token = uuid4()

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                if self._project_authorization is not None:
                    self._authorize_task_id(cursor, task_id)

                # Candidate discovery is deliberately non-locking. Ownership is
                # acquired below in the global task -> attempt -> lease order.
                cursor.execute(
                    f"""
                    SELECT t.id
                    FROM {tasks} AS t
                    JOIN {attempts} AS a
                      ON a.id = t.current_attempt_id
                     AND a.task_id = t.id
                    WHERE (
                        (
                            a.status = %s
                            AND t.status IN (%s, %s)
                            AND COALESCE(a.metadata->>'recovery_blocked', 'false') <> 'true'
                        )
                        OR
                        (
                            t.status = %s
                            AND a.status IN (%s, %s, %s, %s)
                            AND NULLIF(a.metadata->>'last_reconciled_at', '') IS NOT NULL
                            AND a.metadata->>'last_native_status' = a.status
                        )
                    )
                      AND a.metadata->>'dispatch_state' = 'started'
                      AND NULLIF(a.metadata->>'harness_execution_id', '') IS NOT NULL
                      AND (
                          (
                              a.harness_id = 'codex'
                              AND NULLIF(a.metadata->>'native_process_id', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_manifest_path', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL
                          )
                          OR (
                              a.status = 'running'
                              AND a.harness_id IN ('hermes', 'omp')
                              AND a.metadata->>'native_dispatch_mode' = 'detached_windows_supervisor'
                              AND NULLIF(a.metadata->>'supervisor_root_id', '') IS NOT NULL
                              AND a.metadata->>'supervisor_endpoint_id' ~ '^[0-9a-f]{32}$'
                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                                  AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                                  AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id','') IS NOT NULL)
                              )
                          )
                          AND (%s::uuid IS NULL OR t.id=%s)
                          AND NOT EXISTS (SELECT 1 FROM {leases} l WHERE l.task_id=t.id AND l.expires_at>clock_timestamp())
                          AND NOT EXISTS (SELECT 1 FROM {controls} c WHERE c.task_id=t.id)
                        ORDER BY t.updated_at ASC,t.id ASC LIMIT 1""",
                    ("running",TaskStatus.WAITING.value,TaskStatus.EXECUTING.value,
                     TaskStatus.EXECUTING.value,"succeeded","failed","cancelled","interrupted",
                     str(target) if target else None,str(target) if target else None),
                )
                row=cursor.fetchone()
        return _task_from_row(row) if row is not None else None

    def claim_recoverable_task(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        task_id: UUID | str | None = None,
        expected_attempt_id: UUID | str | None = None,
        expected_task_version: int | None = None,
        expected_requirements: tuple[str, ...] | None = None,
        policy_context_fingerprint: str | None = None,
        authorization_decision: AuthorizationDecision | None = None,
    ) -> WorkerLease | None:
        """Reclaim an existing execution after atomic authorization verification."""
        if self._project_authorization is not None:
            if task_id is None:
                self._require_scoped_worker_operation("claim_recoverable_task")
        self._validate_worker(worker_id)
        self._validate_duration(lease_seconds)

        target_task_uuid = UUID(str(task_id)) if task_id is not None else None

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        controls = self._table("frank_task_controls")

        token = uuid4()

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                if self._project_authorization is not None:
                    self._authorize_task_id(cursor, task_id)

                # Candidate discovery is deliberately non-locking. Ownership is
                # acquired below in the global task -> attempt -> lease order.
                cursor.execute(
                    f"""
                    SELECT t.id
                    FROM {tasks} AS t
                    JOIN {attempts} AS a
                      ON a.id = t.current_attempt_id
                     AND a.task_id = t.id
                    WHERE (
                        (
                            a.status = %s
                            AND t.status IN (%s, %s)
                            AND COALESCE(a.metadata->>'recovery_blocked', 'false') <> 'true'
                        )
                        OR
                        (
                            t.status = %s
                            AND a.status IN (%s, %s, %s, %s)
                            AND NULLIF(a.metadata->>'last_reconciled_at', '') IS NOT NULL
                            AND a.metadata->>'last_native_status' = a.status
                        )
                    )
                      AND a.metadata->>'dispatch_state' = 'started'
                      AND NULLIF(a.metadata->>'harness_execution_id', '') IS NOT NULL
                      AND (
                          (
                              a.harness_id = 'codex'
                              AND NULLIF(a.metadata->>'native_process_id', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_manifest_path', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL
                          )
                          OR (
                              a.status = 'running'
                              AND a.harness_id IN ('hermes', 'omp')
                              AND a.metadata->>'native_dispatch_mode' = 'detached_windows_supervisor'
                              AND NULLIF(a.metadata->>'supervisor_root_id', '') IS NOT NULL
                              AND a.metadata->>'supervisor_endpoint_id' ~ '^[0-9a-f]{{32}}
                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                                  AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id','') IS NOT NULL)
                              )
                          )
                          AND (%s::uuid IS NULL OR t.id=%s)
                          AND NOT EXISTS (SELECT 1 FROM {leases} l WHERE l.task_id=t.id AND l.expires_at>clock_timestamp())
                          AND NOT EXISTS (SELECT 1 FROM {controls} c WHERE c.task_id=t.id)
                        ORDER BY t.updated_at ASC,t.id ASC LIMIT 1""",
                    ("running",TaskStatus.WAITING.value,TaskStatus.EXECUTING.value,
                     TaskStatus.EXECUTING.value,"succeeded","failed","cancelled","interrupted",
                     str(target) if target else None,str(target) if target else None),
                )
                row=cursor.fetchone()
        return _task_from_row(row) if row is not None else None

    def claim_recoverable_task(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        task_id: UUID | str | None = None,
        expected_attempt_id: UUID | str | None = None,
        expected_task_version: int | None = None,
        expected_requirements: tuple[str, ...] | None = None,
        policy_context_fingerprint: str | None = None,
        authorization_decision: AuthorizationDecision | None = None,
    ) -> WorkerLease | None:
        """Reclaim an existing execution after atomic authorization verification."""
        if self._project_authorization is not None:
            if task_id is None:
                self._require_scoped_worker_operation("claim_recoverable_task")
        self._validate_worker(worker_id)
        self._validate_duration(lease_seconds)

        target_task_uuid = UUID(str(task_id)) if task_id is not None else None

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        controls = self._table("frank_task_controls")

        token = uuid4()

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                if self._project_authorization is not None:
                    self._authorize_task_id(cursor, task_id)

                # Candidate discovery is deliberately non-locking. Ownership is
                # acquired below in the global task -> attempt -> lease order.
                cursor.execute(
                    f"""
                    SELECT t.id
                    FROM {tasks} AS t
                    JOIN {attempts} AS a
                      ON a.id = t.current_attempt_id
                     AND a.task_id = t.id
                    WHERE (
                        (
                            a.status = %s
                            AND t.status IN (%s, %s)
                            AND COALESCE(a.metadata->>'recovery_blocked', 'false') <> 'true'
                        )
                        OR
                        (
                            t.status = %s
                            AND a.status IN (%s, %s, %s, %s)
                            AND NULLIF(a.metadata->>'last_reconciled_at', '') IS NOT NULL
                            AND a.metadata->>'last_native_status' = a.status
                        )
                    )
                      AND a.metadata->>'dispatch_state' = 'started'
                      AND NULLIF(a.metadata->>'harness_execution_id', '') IS NOT NULL
                      AND (
                          (
                              a.harness_id = 'codex'
                              AND NULLIF(a.metadata->>'native_process_id', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_manifest_path', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL
                          )
                          OR (
                              a.status = 'running'
                              AND a.harness_id IN ('hermes', 'omp')
                              AND a.metadata->>'native_dispatch_mode' = 'detached_windows_supervisor'
                              AND NULLIF(a.metadata->>'supervisor_root_id', '') IS NOT NULL
                              AND a.metadata->>'supervisor_endpoint_id' ~ '^[0-9a-f]{32}$'
                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{{0,9}}
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                                  AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                                  AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id','') IS NOT NULL)
                              )
                          )
                          AND (%s::uuid IS NULL OR t.id=%s)
                          AND NOT EXISTS (SELECT 1 FROM {leases} l WHERE l.task_id=t.id AND l.expires_at>clock_timestamp())
                          AND NOT EXISTS (SELECT 1 FROM {controls} c WHERE c.task_id=t.id)
                        ORDER BY t.updated_at ASC,t.id ASC LIMIT 1""",
                    ("running",TaskStatus.WAITING.value,TaskStatus.EXECUTING.value,
                     TaskStatus.EXECUTING.value,"succeeded","failed","cancelled","interrupted",
                     str(target) if target else None,str(target) if target else None),
                )
                row=cursor.fetchone()
        return _task_from_row(row) if row is not None else None

    def claim_recoverable_task(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        task_id: UUID | str | None = None,
        expected_attempt_id: UUID | str | None = None,
        expected_task_version: int | None = None,
        expected_requirements: tuple[str, ...] | None = None,
        policy_context_fingerprint: str | None = None,
        authorization_decision: AuthorizationDecision | None = None,
    ) -> WorkerLease | None:
        """Reclaim an existing execution after atomic authorization verification."""
        if self._project_authorization is not None:
            if task_id is None:
                self._require_scoped_worker_operation("claim_recoverable_task")
        self._validate_worker(worker_id)
        self._validate_duration(lease_seconds)

        target_task_uuid = UUID(str(task_id)) if task_id is not None else None

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        controls = self._table("frank_task_controls")

        token = uuid4()

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                if self._project_authorization is not None:
                    self._authorize_task_id(cursor, task_id)

                # Candidate discovery is deliberately non-locking. Ownership is
                # acquired below in the global task -> attempt -> lease order.
                cursor.execute(
                    f"""
                    SELECT t.id
                    FROM {tasks} AS t
                    JOIN {attempts} AS a
                      ON a.id = t.current_attempt_id
                     AND a.task_id = t.id
                    WHERE (
                        (
                            a.status = %s
                            AND t.status IN (%s, %s)
                            AND COALESCE(a.metadata->>'recovery_blocked', 'false') <> 'true'
                        )
                        OR
                        (
                            t.status = %s
                            AND a.status IN (%s, %s, %s, %s)
                            AND NULLIF(a.metadata->>'last_reconciled_at', '') IS NOT NULL
                            AND a.metadata->>'last_native_status' = a.status
                        )
                    )
                      AND a.metadata->>'dispatch_state' = 'started'
                      AND NULLIF(a.metadata->>'harness_execution_id', '') IS NOT NULL
                      AND (
                          (
                              a.harness_id = 'codex'
                              AND NULLIF(a.metadata->>'native_process_id', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_manifest_path', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL
                          )
                          OR (
                              a.status = 'running'
                              AND a.harness_id IN ('hermes', 'omp')
                              AND a.metadata->>'native_dispatch_mode' = 'detached_windows_supervisor'
                              AND NULLIF(a.metadata->>'supervisor_root_id', '') IS NOT NULL
                              AND a.metadata->>'supervisor_endpoint_id' ~ '^[0-9a-f]{{32}}
                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                                  AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{{0,9}}
                                  AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id','') IS NOT NULL)
                              )
                          )
                          AND (%s::uuid IS NULL OR t.id=%s)
                          AND NOT EXISTS (SELECT 1 FROM {leases} l WHERE l.task_id=t.id AND l.expires_at>clock_timestamp())
                          AND NOT EXISTS (SELECT 1 FROM {controls} c WHERE c.task_id=t.id)
                        ORDER BY t.updated_at ASC,t.id ASC LIMIT 1""",
                    ("running",TaskStatus.WAITING.value,TaskStatus.EXECUTING.value,
                     TaskStatus.EXECUTING.value,"succeeded","failed","cancelled","interrupted",
                     str(target) if target else None,str(target) if target else None),
                )
                row=cursor.fetchone()
        return _task_from_row(row) if row is not None else None

    def claim_recoverable_task(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        task_id: UUID | str | None = None,
        expected_attempt_id: UUID | str | None = None,
        expected_task_version: int | None = None,
        expected_requirements: tuple[str, ...] | None = None,
        policy_context_fingerprint: str | None = None,
        authorization_decision: AuthorizationDecision | None = None,
    ) -> WorkerLease | None:
        """Reclaim an existing execution after atomic authorization verification."""
        if self._project_authorization is not None:
            if task_id is None:
                self._require_scoped_worker_operation("claim_recoverable_task")
        self._validate_worker(worker_id)
        self._validate_duration(lease_seconds)

        target_task_uuid = UUID(str(task_id)) if task_id is not None else None

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        controls = self._table("frank_task_controls")

        token = uuid4()

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                if self._project_authorization is not None:
                    self._authorize_task_id(cursor, task_id)

                # Candidate discovery is deliberately non-locking. Ownership is
                # acquired below in the global task -> attempt -> lease order.
                cursor.execute(
                    f"""
                    SELECT t.id
                    FROM {tasks} AS t
                    JOIN {attempts} AS a
                      ON a.id = t.current_attempt_id
                     AND a.task_id = t.id
                    WHERE (
                        (
                            a.status = %s
                            AND t.status IN (%s, %s)
                            AND COALESCE(a.metadata->>'recovery_blocked', 'false') <> 'true'
                        )
                        OR
                        (
                            t.status = %s
                            AND a.status IN (%s, %s, %s, %s)
                            AND NULLIF(a.metadata->>'last_reconciled_at', '') IS NOT NULL
                            AND a.metadata->>'last_native_status' = a.status
                        )
                    )
                      AND a.metadata->>'dispatch_state' = 'started'
                      AND NULLIF(a.metadata->>'harness_execution_id', '') IS NOT NULL
                      AND (
                          (
                              a.harness_id = 'codex'
                              AND NULLIF(a.metadata->>'native_process_id', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_manifest_path', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL
                          )
                          OR (
                              a.status = 'running'
                              AND a.harness_id IN ('hermes', 'omp')
                              AND a.metadata->>'native_dispatch_mode' = 'detached_windows_supervisor'
                              AND NULLIF(a.metadata->>'supervisor_root_id', '') IS NOT NULL
                              AND a.metadata->>'supervisor_endpoint_id' ~ '^[0-9a-f]{{32}}
                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                                  AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id','') IS NOT NULL)
                              )
                          )
                          AND (%s::uuid IS NULL OR t.id=%s)
                          AND NOT EXISTS (SELECT 1 FROM {leases} l WHERE l.task_id=t.id AND l.expires_at>clock_timestamp())
                          AND NOT EXISTS (SELECT 1 FROM {controls} c WHERE c.task_id=t.id)
                        ORDER BY t.updated_at ASC,t.id ASC LIMIT 1""",
                    ("running",TaskStatus.WAITING.value,TaskStatus.EXECUTING.value,
                     TaskStatus.EXECUTING.value,"succeeded","failed","cancelled","interrupted",
                     str(target) if target else None,str(target) if target else None),
                )
                row=cursor.fetchone()
        return _task_from_row(row) if row is not None else None

    def claim_recoverable_task(
        self,
        worker_id: str,
        *,
        lease_seconds: int = 60,
        task_id: UUID | str | None = None,
        expected_attempt_id: UUID | str | None = None,
        expected_task_version: int | None = None,
        expected_requirements: tuple[str, ...] | None = None,
        policy_context_fingerprint: str | None = None,
        authorization_decision: AuthorizationDecision | None = None,
    ) -> WorkerLease | None:
        """Reclaim an existing execution after atomic authorization verification."""
        if self._project_authorization is not None:
            if task_id is None:
                self._require_scoped_worker_operation("claim_recoverable_task")
        self._validate_worker(worker_id)
        self._validate_duration(lease_seconds)

        target_task_uuid = UUID(str(task_id)) if task_id is not None else None

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        controls = self._table("frank_task_controls")

        token = uuid4()

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                if self._project_authorization is not None:
                    self._authorize_task_id(cursor, task_id)

                # Candidate discovery is deliberately non-locking. Ownership is
                # acquired below in the global task -> attempt -> lease order.
                cursor.execute(
                    f"""
                    SELECT t.id
                    FROM {tasks} AS t
                    JOIN {attempts} AS a
                      ON a.id = t.current_attempt_id
                     AND a.task_id = t.id
                    WHERE (
                        (
                            a.status = %s
                            AND t.status IN (%s, %s)
                            AND COALESCE(a.metadata->>'recovery_blocked', 'false') <> 'true'
                        )
                        OR
                        (
                            t.status = %s
                            AND a.status IN (%s, %s, %s, %s)
                            AND NULLIF(a.metadata->>'last_reconciled_at', '') IS NOT NULL
                            AND a.metadata->>'last_native_status' = a.status
                        )
                    )
                      AND a.metadata->>'dispatch_state' = 'started'
                      AND NULLIF(a.metadata->>'harness_execution_id', '') IS NOT NULL
                      AND (
                          (
                              a.harness_id = 'codex'
                              AND NULLIF(a.metadata->>'native_process_id', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_manifest_path', '') IS NOT NULL
                              AND NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL
                          )
                          OR (
                              a.status = 'running'
                              AND a.harness_id IN ('hermes', 'omp')
                              AND a.metadata->>'native_dispatch_mode' = 'detached_windows_supervisor'
                              AND NULLIF(a.metadata->>'supervisor_root_id', '') IS NOT NULL
                              AND a.metadata->>'supervisor_endpoint_id' ~ '^[0-9a-f]{{32}}
                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{{0,9}}
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{0,9}$'
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                              AND a.metadata->>'supervisor_pid' ~ '^[1-9][0-9]{{0,9}}
                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})

                              AND (a.harness_id <> 'omp' OR NULLIF(a.metadata->>'native_session_id', '') IS NOT NULL)
                          )
                      )
                      AND (%s::uuid IS NULL OR t.id = %s)
                      AND NOT EXISTS (
                          SELECT 1 FROM {leases} AS l
                          WHERE l.task_id = t.id
                            AND l.expires_at > clock_timestamp()
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM {controls} AS c
                          WHERE c.task_id = t.id
                      )
                    ORDER BY t.updated_at ASC, t.id ASC
                    LIMIT 1
                    """,
                    (
                        "running",
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.EXECUTING.value,
                        "succeeded",
                        "failed",
                        "cancelled",
                        "interrupted",
                        str(target_task_uuid) if target_task_uuid else None,
                        str(target_task_uuid) if target_task_uuid else None,
                    ),
                )
                candidate = cursor.fetchone()
                if candidate is None:
                    return None

                task_id = UUID(str(candidate[0]))
                cursor.execute(
                    f"""
                    SELECT status, current_attempt_id, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE SKIP LOCKED
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    return None
                previous_status = str(task_row[0])
                current_attempt_id = task_row[1]
                current_task_version = int(task_row[2])
                if current_attempt_id is None:
                    return None

                attempt_id = UUID(str(current_attempt_id))
                cursor.execute(
                    f"""
                    SELECT id, status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    return None
                if str(attempt_row[0]) != str(current_attempt_id):
                    return None
                attempt_status = str(attempt_row[1])
                metadata = attempt_row[2] or {}
                harness_id = str(attempt_row[3])

                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except (TypeError, ValueError):
                        return None
                if not isinstance(metadata, dict):
                    return None

                terminal_statuses = {"succeeded", "failed", "cancelled", "interrupted"}
                is_terminal = attempt_status in terminal_statuses
                required_native_fields = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                codex_identity_complete = (
                    harness_id == "codex"
                    and all(
                        isinstance(metadata.get(key), str) and metadata[key].strip()
                        for key in required_native_fields
                    )
                )
                supervisor_pid = metadata.get("supervisor_pid")
                detached_identity_complete = (
                    harness_id in {"hermes", "omp"}
                    and attempt_status == "running"
                    and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                    and isinstance(metadata.get("harness_execution_id"), str)
                    and bool(metadata["harness_execution_id"].strip())
                    and isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                    and isinstance(supervisor_pid, str)
                    and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                    and (harness_id != "omp" or (
                        isinstance(metadata.get("native_session_id"), str)
                        and bool(metadata["native_session_id"].strip())
                    ))
                )
                if (
                    metadata.get("dispatch_state") != "started"
                    or not (codex_identity_complete or detached_identity_complete)
                    or (is_terminal and not codex_identity_complete)
                ):
                    return None
                if is_terminal:
                    if (
                        previous_status != TaskStatus.EXECUTING.value
                        or not metadata.get("last_reconciled_at")
                        or metadata.get("last_native_status") != attempt_status
                    ):
                        return None
                elif (
                    attempt_status != "running"
                    or previous_status not in (
                        TaskStatus.WAITING.value,
                        TaskStatus.EXECUTING.value,
                    )
                    or str(metadata.get("recovery_blocked", "false")).lower() == "true"
                ):
                    return None

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    return None

                cursor.execute(
                    f"""
                    SELECT worker_id, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                old_lease = cursor.fetchone()
                if old_lease is not None and old_lease[1]:
                    return None

                supplied_auth = any(value is not None for value in (
                    expected_attempt_id, expected_task_version, expected_requirements,
                    policy_context_fingerprint, authorization_decision,
                ))
                if supplied_auth:
                    if (expected_attempt_id is None or expected_task_version is None
                        or expected_requirements is None
                        or not isinstance(policy_context_fingerprint, str)
                        or not policy_context_fingerprint.strip()
                        or not isinstance(authorization_decision, AuthorizationDecision)
                        or current_task_version != expected_task_version
                        or str(attempt_id) != str(expected_attempt_id)
                        or authorization_decision.outcome not in (
                            AuthorizationOutcome.SATISFIED,
                            AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL,
                        )
                        or authorization_decision.policy_context_fingerprint != policy_context_fingerprint
                        or set(authorization_decision.requirements_evaluated) != set(expected_requirements)
                        or len(authorization_decision.requirements_evaluated) != len(expected_requirements)):
                        return None
                    cursor.execute(
                        f"""SELECT id,task_id,sequence,event_type,actor,from_status,to_status,payload,occurred_at
                            FROM {events} WHERE task_id=%s ORDER BY sequence ASC""",
                        (str(task_id),),
                    )
                    recovery_events=tuple(_event_from_row(erow) for erow in cursor.fetchall())
                    original_claims=[event for event in recovery_events if event.event_type == "worker.task_claimed"]
                    if not original_claims or not isinstance(original_claims[-1].payload, dict):
                        return None
                    if original_claims[-1].payload.get("authorization_outcome") != authorization_decision.outcome.value:
                        return None
                    if original_claims[-1].payload.get("policy_reference") != authorization_decision.policy_reference:
                        return None
                    valid,_=verify_recovery_authorization(
                        recovery_events,requirements=expected_requirements,
                        policy_context_fingerprint=policy_context_fingerprint)
                    if not valid:
                        return None
                    if authorization_decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                        approved,_=verify_approval_for_dispatch(
                            recovery_events,requirements=expected_requirements,
                            policy_context_fingerprint=policy_context_fingerprint)
                        if not approved:
                            return None

                previous_worker = str(old_lease[0]) if old_lease else None

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND expires_at <= clock_timestamp()
                    """,
                    (str(task_id),),
                )
                reclaimed = cursor.rowcount > 0

                cursor.execute(
                    f"""
                    INSERT INTO {leases} (
                        task_id, worker_id, lease_token,
                        leased_at, heartbeat_at, expires_at
                    ) VALUES (
                        %s, %s, %s, clock_timestamp(), clock_timestamp(),
                        clock_timestamp() + (%s * INTERVAL '1 second')
                    )
                    RETURNING leased_at, heartbeat_at, expires_at
                    """,
                    (str(task_id), worker_id, str(token), lease_seconds),
                )
                lease_row = cursor.fetchone()
                if lease_row is None:
                    raise WorkerCoordinationError(
                        "Database did not return the recovery lease timestamps."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, version = version + 1, updated_at = clock_timestamp()
                    WHERE id = %s AND status = %s
                    RETURNING version
                    """,
                    (TaskStatus.EXECUTING.value, str(task_id), previous_status),
                )
                if cursor.fetchone() is None:
                    raise WorkerCoordinationError(
                        "Task changed during execution recovery claim."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events} WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                sequence = cursor.fetchone()[0]

                event_type = (
                    "worker.terminal_execution_reclaimed"
                    if is_terminal else "worker.execution_reclaimed"
                )
                payload = json.dumps({
                    "existing_execution": True,
                    "new_dispatch": False,
                    "attempt_id": str(attempt_id),
                    "attempt_status": attempt_status,
                    "previous_worker_id": previous_worker,
                    "reclaimed_expired_lease": reclaimed,
                    "terminal_reconciliation": is_terminal,
                    "last_reconciled_at": metadata.get("last_reconciled_at") if is_terminal else None,
                    "native_exit_confirmed": metadata.get("native_exit_confirmed"),
                })

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence, event_type, worker_id,
                        previous_status, TaskStatus.EXECUTING.value, payload,
                    ),
                )

        return WorkerLease(
            task_id=task_id,
            worker_id=worker_id,
            token=token,
            leased_at=lease_row[0],
            heartbeat_at=lease_row[1],
            expires_at=lease_row[2],
        )

    def recover_expired_leases(self, *, limit: int = 50) -> tuple[UUID, ...]:
        """Clean orphan leases without assuming expired execution has stopped.

        EXECUTING tasks retain their expired lease and execution evidence.
        A recovery worker must claim the existing execution through
        claim_recoverable_task(); this method never makes it redispatchable.
        """
        self._require_scoped_worker_operation("recover_expired_leases")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Recovery limit must be between 1 and 500.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = self._table("frank_worker_leases")
        attempts = self._table("frank_execution_attempts")
        cleaned: list[UUID] = []

        with self.database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT task_id
                    FROM {leases}
                    WHERE expires_at <= clock_timestamp()
                    ORDER BY expires_at ASC, task_id ASC
                    LIMIT %s
                    """,
                    (limit,),
                )
                rows = cursor.fetchall()

                for (task_id_raw,) in rows:
                    task_id = UUID(str(task_id_raw))

                    # Global lock order: task -> attempt -> lease.
                    cursor.execute(
                        f"""
                        SELECT status, version, current_attempt_id
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE SKIP LOCKED
                        """,
                        (str(task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        continue

                    status = str(task_row[0])
                    version = int(task_row[1])
                    attempt_id_raw = task_row[2]

                    attempt_id = None
                    attempt_status = None
                    harness_id = None
                    metadata = {}

                    if (
                        status == TaskStatus.EXECUTING.value
                        and attempt_id_raw is not None
                    ):
                        cursor.execute(
                            f"""
                            SELECT id, status, harness_id, metadata
                            FROM {attempts}
                            WHERE id = %s AND task_id = %s
                            FOR UPDATE
                            """,
                            (str(attempt_id_raw), str(task_id)),
                        )
                        attempt = cursor.fetchone()
                        if attempt is not None:
                            attempt_id = str(attempt[0])
                            attempt_status = str(attempt[1])
                            harness_id = str(attempt[2])
                            metadata = (
                                attempt[3]
                                if isinstance(attempt[3], dict)
                                else {}
                            )

                    cursor.execute(
                        f"""
                        SELECT worker_id, expires_at,
                               expires_at <= clock_timestamp()
                        FROM {leases}
                        WHERE task_id = %s
                        FOR UPDATE
                        """,
                        (str(task_id),),
                    )
                    lease = cursor.fetchone()
                    if lease is None or not lease[2]:
                        continue

                    worker_id = str(lease[0])
                    lease_expires_at = lease[1]

                    if status == TaskStatus.EXECUTING.value:
                        dispatch_state = metadata.get("dispatch_state")
                        required_codex_fields = (
                            "harness_execution_id",
                            "native_process_id",
                            "native_manifest_path",
                            "native_session_id",
                        )
                        codex_metadata_complete = all(
                            isinstance(metadata.get(key), str)
                            and bool(metadata.get(key).strip())
                            for key in required_codex_fields
                        )
                        supervisor_pid = metadata.get("supervisor_pid")
                        detached_metadata_complete = (
                            harness_id in {"hermes", "omp"}
                            and metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
                            and isinstance(metadata.get("supervisor_root_id"), str)
                            and bool(metadata["supervisor_root_id"].strip())
                            and isinstance(metadata.get("supervisor_endpoint_id"), str)
                            and re.fullmatch(r"[0-9a-f]{32}", metadata["supervisor_endpoint_id"]) is not None
                            and isinstance(supervisor_pid, str)
                            and re.fullmatch(r"[1-9][0-9]{0,9}", supervisor_pid) is not None
                            and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                        )

                        if metadata.get("recovery_blocked") is True or str(
                            metadata.get("recovery_blocked", "false")
                        ).lower() == "true":
                            classification = "recovery_already_blocked"
                        elif (
                            harness_id == "codex"
                            and attempt_status == "running"
                            and dispatch_state == "started"
                            and codex_metadata_complete
                        ):
                            classification = "existing_codex_execution"
                        elif (
                            attempt_status == "running"
                            and dispatch_state == "started"
                            and detached_metadata_complete
                        ):
                            classification = "existing_detached_supervisor_execution"
                        elif dispatch_state in ("started", "ambiguous") or dispatch_state:
                            classification = "ambiguous_dispatch"
                        elif attempt_id is None:
                            classification = "missing_current_attempt"
                        elif attempt_status == "running":
                            classification = "unsupported_running_execution"
                        else:
                            classification = "inconsistent_executing_task"

                        # Record the detection once per task/attempt/expired
                        # lease owner. Never delete the lease or alter task
                        # status here: expiry does not prove native exit.
                        cursor.execute(
                            f"""
                            SELECT 1
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type = %s
                              AND payload->>'worker_id' = %s
                              AND COALESCE(payload->>'attempt_id', '') = %s
                              AND payload->>'lease_expires_at' = %s
                            LIMIT 1
                            """,
                            (
                                str(task_id),
                                "worker.lease_expiry_recovery_deferred",
                                str(worker_id),
                                attempt_id or "",
                                lease_expires_at.isoformat(),
                            ),
                        )

                        already_recorded = cursor.fetchone() is not None

                        if not already_recorded:
                            cursor.execute(
                                f"""
                                SELECT COALESCE(MAX(sequence), 0) + 1
                                FROM {events}
                                WHERE task_id = %s
                                """,
                                (str(task_id),),
                            )
                            sequence = cursor.fetchone()[0]

                            payload = json.dumps({
                                "classification": classification,
                                "worker_id": str(worker_id),
                                "attempt_id": attempt_id,
                                "dispatch_state": dispatch_state,
                                "lease_expired": True,
                                "lease_expires_at": lease_expires_at.isoformat(),
                                "lease_retained": True,
                                "new_dispatch": False,
                                "native_process_stopped": False,
                                "recovery_action": (
                                    "claim_existing_execution"
                                    if classification in {
                                        "existing_codex_execution",
                                        "existing_detached_supervisor_execution",
                                    }
                                    else "manual_reconciliation_required"
                                ),
                            })

                            cursor.execute(
                                f"""
                                INSERT INTO {events} (
                                    id, task_id, sequence, event_type, actor,
                                    from_status, to_status, payload, occurred_at
                                ) VALUES (
                                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb, clock_timestamp()
                                )
                                """,
                                (
                                    str(uuid4()),
                                    str(task_id),
                                    sequence,
                                    "worker.lease_expiry_recovery_deferred",
                                    "system",
                                    TaskStatus.EXECUTING.value,
                                    TaskStatus.EXECUTING.value,
                                    payload,
                                ),
                            )

                        # Intentionally retain the expired lease. The
                        # recoverable-task claim path will lock it, verify
                        # expiry, replace it, and preserve the attempt.
                        continue

                    # Preserve the existing cleanup behavior for tasks that
                    # are no longer executing.
                    cursor.execute(
                        f"DELETE FROM {leases} WHERE task_id = %s",
                        (str(task_id),),
                    )
                    cleaned.append(task_id)

        return tuple(cleaned)

    def fail_pre_dispatch_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically fail a definitely undispatched attempt and release its lease."""
        if not isinstance(failure_type, str) or not failure_type or len(failure_type) > 128:
            raise ValueError("Invalid pre-dispatch failure type.")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")

        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                # Preserve the repository-wide task -> attempt -> lease lock order.
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")
                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing pre-dispatch finalization."
                    )
                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status, metadata, harness_id
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")
                if attempt_row[0] != "queued":
                    raise WorkerCoordinationError(
                        "Attempt is no longer queued; refusing pre-dispatch finalization."
                    )

                metadata = attempt_row[1] or {}
                if not isinstance(metadata, dict):
                    raise WorkerCoordinationError("Attempt metadata is invalid.")
                if metadata.get("dispatch_state"):
                    raise WorkerCoordinationError(
                        "Dispatch intent exists; preserving execution evidence and lease."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp(), clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; refusing pre-dispatch finalization."
                    )

                now = lease_row[3]
                metadata["pre_dispatch_failure_type"] = failure_type
                metadata["pre_dispatch_failed_at"] = now.isoformat()

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = COALESCE(started_at, %s),
                        finished_at = %s
                    WHERE id = %s AND task_id = %s AND status = %s
                    """,
                    (
                        "failed",
                        json.dumps(metadata, allow_nan=False),
                        "pre_dispatch_failure",
                        now,
                        now,
                        str(attempt_id),
                        str(lease.task_id),
                        "queued",
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Attempt changed during pre-dispatch finalization."
                    )

                # Append the attempt event first, then the task-finalization event.
                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "attempt.status_changed",
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "from_status": "queued",
                            "to_status": "failed",
                            "harness_id": attempt_row[2],
                            "failure_category": "pre_dispatch_failure",
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 2,
                        updated_at = clock_timestamp(),
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during pre-dispatch finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        TaskStatus.FAILED.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": "failed",
                            "failure_category": "pre_dispatch_failure",
                            "lease_released": True,
                        }),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return TaskStatus.FAILED

    def finalize_execution(
        self,
        lease: WorkerLease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ) -> TaskStatus:
        """Atomically finalize a terminal attempt and release its lease."""
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        leases = self._table("frank_worker_leases")
        events = self._table("frank_task_events")
        controls = self._table("frank_task_controls")


        with self.database.connect(purpose="worker.release") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, lease.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version, current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise WorkerCoordinationError("Task not found.")

                if task_row[0] != TaskStatus.EXECUTING.value:
                    raise WorkerCoordinationError(
                        "Task is not executing; refusing finalization."
                    )

                if str(task_row[2]) != str(attempt_id):
                    raise WorkerCoordinationError(
                        "Attempt is not the task's current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt_id), str(lease.task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise WorkerCoordinationError("Attempt not found.")

                attempt_status = attempt_row[0]
                targets = {
                    "succeeded": TaskStatus.COMPLETED,
                    "failed": TaskStatus.FAILED,
                    "cancelled": TaskStatus.CANCELLED,
                    "interrupted": TaskStatus.FAILED,
                }
                target = targets.get(attempt_status)
                if target is None:
                    raise WorkerCoordinationError(
                        "Attempt is not in a supported terminal state."
                    )

                cursor.execute(
                    f"""
                    SELECT worker_id, lease_token, expires_at > clock_timestamp()
                    FROM {leases}
                    WHERE task_id = %s
                    FOR UPDATE
                    """,
                    (str(lease.task_id),),
                )
                lease_row = cursor.fetchone()
                if (
                    lease_row is None
                    or lease_row[0] != lease.worker_id
                    or str(lease_row[1]) != str(lease.token)
                    or not lease_row[2]
                ):
                    raise WorkerCoordinationError(
                        "Worker no longer owns an unexpired task lease."
                    )

                cursor.execute(
                    f"""
                    SELECT 1
                    FROM {controls}
                    WHERE task_id = %s
                    LIMIT 1
                    """,
                    (str(lease.task_id),),
                )
                if cursor.fetchone() is not None:
                    raise WorkerCoordinationError(
                        "A task control is pending; finalize through "
                        "the control checkpoint."
                    )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = version + 1,
                        updated_at = clock_timestamp(),
                        completed_at = CASE WHEN %s THEN clock_timestamp() ELSE NULL END
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target.value,
                        target == TaskStatus.COMPLETED,
                        str(lease.task_id),
                        task_row[1],
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Task changed during finalization."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(lease.task_id),),
                )
                sequence = cursor.fetchone()[0]

                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, clock_timestamp()
                    )
                    """,
                    (
                        str(uuid4()),
                        str(lease.task_id),
                        sequence,
                        "task.execution_finalized",
                        actor,
                        TaskStatus.EXECUTING.value,
                        target.value,
                        json.dumps({
                            "attempt_id": str(attempt_id),
                            "attempt_status": attempt_status,
                            "lease_released": True,
                        }),
                    ),
                )

                cursor.execute(
                    f"""
                    DELETE FROM {leases}
                    WHERE task_id = %s
                      AND worker_id = %s
                      AND lease_token = %s
                    """,
                    (
                        str(lease.task_id),
                        lease.worker_id,
                        str(lease.token),
                    ),
                )
                if cursor.rowcount != 1:
                    raise WorkerCoordinationError(
                        "Lease ownership changed during finalization."
                    )

        return target



def json_payload(worker_id: str) -> str:
    """Encode a worker identifier as a safe JSON string object."""
    import json
    return json.dumps({"expired_worker_id": worker_id})
