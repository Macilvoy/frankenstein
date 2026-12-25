"""Durable PostgreSQL repositories for orchestration tasks.

The supplied connection factory must return a psycopg-compatible DB-API
connection. Repository methods own their transactions.

Task state and its event are committed in the same transaction.
Credentials and raw connection strings are never persisted here.
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Mapping
from uuid import UUID, uuid4

from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.task_analysis import (
    ApprovedTaskAnalysis,
    TaskAnalysis,
    task_analysis_fingerprint,
    task_request_fingerprint,
    validate_approved_task_analysis,
    validate_task_analysis,
)
from core.orchestrator.models import (
    TaskExecutionResult,
    AttemptStatus,
    ExecutionAttempt,
    TaskEvent,
    TaskRecord,
    TaskRequest,
    TaskResourceReference,
    TaskStatus,
)
from core.orchestrator.state_machine import (
    InvalidTaskTransition,
    transition_task,
)
from core.policies.authorization import (
    ApprovalEvidence,
    AuthenticatedPrincipal,
    AuthenticatedPrincipalProvider,
    AuthorizationDecision,
    AuthorizationOutcome,
    RejectionEvidence,
    validate_approver_identity,
    validate_no_sensitive_data,
)


class RepositoryError(RuntimeError):
    """Base repository failure."""


class TaskNotFoundError(RepositoryError):
    """The requested task does not exist."""


class ConcurrentTaskUpdateError(RepositoryError):
    """The task changed since the caller last read it."""


class DuplicateTaskError(RepositoryError):
    """A task or execution attempt with the same identifier exists."""


def _json_value(value: Any) -> Any:
    """Convert supported model values to JSON-safe structures."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if hasattr(value, "value") and isinstance(value.value, str):
        return value.value
    if isinstance(value, Mapping):
        return {str(k): _json_value(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    raise TypeError(f"Unsupported JSON value: {type(value).__name__}")


def _request_json(request: TaskRequest) -> dict[str, Any]:
    return _json_value(asdict(request))


def _request_from_json(value: Mapping[str, Any]) -> TaskRequest:
    return TaskRequest(
        request=value["request"],
        intended_outcome=value.get("intended_outcome"),
        explicit_requirements=tuple(value.get("explicit_requirements", ())),
        acceptance_criteria=tuple(value.get("acceptance_criteria", ())),
        project_id=value.get("project_id"),
        checkout_id=value.get("checkout_id"),
        user_constraints=tuple(value.get("user_constraints", ())),
        authorization_requirements=tuple(
            value.get("authorization_requirements", ())
        ),
        task_resources=tuple(
            TaskResourceReference(**entry)
            for entry in value.get("task_resources", ())
        ),
    )


def _task_from_row(row: tuple[Any, ...]) -> TaskRecord:
    return TaskRecord(
        id=str(row[0]),
        request=_request_from_json(row[1]),
        status=TaskStatus(row[2]),
        created_at=row[3],
        updated_at=row[4],
        version=row[5],
        parent_task_id=str(row[6]) if row[6] else None,
        attempt_count=row[7],
        current_attempt_id=str(row[8]) if row[8] else None,
    )


def _attempt_from_row(row: tuple[Any, ...]) -> ExecutionAttempt:
    return ExecutionAttempt(
        id=str(row[0]),
        task_id=str(row[1]),
        status=AttemptStatus(row[2]),
        role_id=row[3],
        harness_id=row[4],
        model_id=row[5],
        started_at=row[6],
        finished_at=row[7],
        failure_category=row[8],
        metadata=row[9] or {},
    )


def _event_from_row(row: tuple[Any, ...]) -> TaskEvent:
    return TaskEvent(
        id=str(row[0]),
        task_id=str(row[1]),
        sequence=row[2],
        event_type=row[3],
        actor=row[4],
        from_status=TaskStatus(row[5]) if row[5] else None,
        to_status=TaskStatus(row[6]) if row[6] else None,
        payload=row[7] or {},
        occurred_at=row[8],
    )


class PostgresTaskRepository:
    """Persistent task, attempt and event storage."""

    _project_authorization: Any | None = None

    def __init__(
        self,
        database: DatabaseRuntime,
        *,
        authenticated_principal_provider: AuthenticatedPrincipalProvider | None = None,
        require_authenticated_approvals: bool = False,
        maximum_approval_authentication_age_seconds: int = 300,
        project_authorization_resolver: Any | None = None,
    ) -> None:
        if not isinstance(require_authenticated_approvals, bool):
            raise TypeError("require_authenticated_approvals must be a boolean")
        if (
            isinstance(maximum_approval_authentication_age_seconds, bool)
            or not isinstance(maximum_approval_authentication_age_seconds, int)
            or not 1 <= maximum_approval_authentication_age_seconds <= 3600
        ):
            raise ValueError("maximum approval authentication age must be 1..3600 seconds")
        if require_authenticated_approvals and not callable(
            getattr(authenticated_principal_provider, "resolve_current_principal", None)
        ):
            raise ValueError(
                "A trusted authenticated-principal provider is required when authenticated approvals are enforced"
            )
        self.database = database
        self._authenticated_principal_provider = authenticated_principal_provider
        self._require_authenticated_approvals = require_authenticated_approvals
        self._maximum_approval_authentication_age_seconds = maximum_approval_authentication_age_seconds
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
        self._schema = '"' + schema.replace('"', '""') + '"'

    @property
    def requires_authenticated_approvals(self) -> bool:
        """Whether this repository independently enforces authenticated approval."""
        return self._require_authenticated_approvals

    def _authorize_request(self, request: TaskRequest) -> None:
        """Enforce the deployment project policy at the repository boundary."""
        if self._project_authorization is None:
            return
        try:
            self._project_authorization.authorize_request(request)
        except Exception as exc:
            raise RepositoryError(
                f"Project authorization failed: {type(exc).__name__}"
            ) from exc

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
            raise TaskNotFoundError(str(task_id))
        value = row[0]
        if isinstance(value, str):
            value = json.loads(value)
        self._authorize_request(_request_from_json(value))

    def _resolve_approval_principal(
        self, expected_subject: str,
    ) -> AuthenticatedPrincipal:
        """Resolve and validate the trusted human identity for a decision."""
        resolver = getattr(
            self._authenticated_principal_provider, "resolve_current_principal", None
        )
        if not callable(resolver):
            raise RepositoryError("Trusted authenticated-principal provider is unavailable")
        try:
            principal = resolver()
        except Exception as exc:
            raise RepositoryError(
                f"Authenticated-principal resolution failed: {type(exc).__name__}"
            ) from exc
        if not isinstance(principal, AuthenticatedPrincipal):
            raise RepositoryError("Authentication provider returned an invalid principal")
        now = datetime.now(timezone.utc)
        authenticated_at = principal.authenticated_at.astimezone(timezone.utc)
        expires_at = principal.expires_at.astimezone(timezone.utc)
        age = (now - authenticated_at).total_seconds()
        if age < -30:
            raise RepositoryError("Authenticated principal timestamp is in the future")
        if age > self._maximum_approval_authentication_age_seconds:
            raise RepositoryError("Authenticated principal is too old for approval")
        if expires_at <= now:
            raise RepositoryError("Authenticated principal has expired")
        if principal.subject != expected_subject:
            raise RepositoryError("Authenticated principal does not match approval actor")
        return principal

    def _table(self, name: str) -> str:
        allowed = {
            "frank_tasks",
            "frank_execution_attempts",
            "frank_task_events",
            "frank_execution_artifacts",
            "frank_execution_results",
        }
        if name not in allowed:
            raise ValueError("Unknown repository table.")
        return f"{self._schema}.{name}"

    def list_task_resource_references(
        self,
    ) -> tuple[tuple[str, tuple[TaskResourceReference, ...]], ...]:
        """Read every persisted task ID and its resource pins for retention audits.

        This deliberately selects only task IDs and request JSON. It does not
        return task descriptions, outcomes, events, or execution metadata.
        If project authorization is configured, every request is checked; an
        inaccessible or malformed task makes the whole enumeration fail so
        callers cannot mistake a partial result for a complete inventory.
        """
        tasks = self._table("frank_tasks")
        try:
            with self.database.connect(
                purpose="task.resource.retention.inventory"
            ) as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"SELECT id, request FROM {tasks} ORDER BY id"
                    )
                    rows = cursor.fetchall()
            result: list[tuple[str, tuple[TaskResourceReference, ...]]] = []
            for task_id, request_value in rows:
                if isinstance(request_value, str):
                    request_value = json.loads(request_value)
                if not isinstance(request_value, Mapping):
                    raise ValueError("Persisted task request is not an object")
                request = _request_from_json(request_value)
                self._authorize_request(request)
                result.append((str(task_id), request.task_resources))
            return tuple(result)
        except RepositoryError:
            raise
        except Exception as exc:
            raise RepositoryError(
                f"Task resource reference inventory failed: {type(exc).__name__}"
            ) from exc

    def create_task(self, task: TaskRecord, *, actor: str = "user") -> TaskRecord:
        self._authorize_request(task.request)
        if task.status != TaskStatus.CREATED:
            raise ValueError("New tasks must begin in CREATED state.")
        if task.version != 0:
            raise ValueError("New tasks must have version zero.")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        event_id = uuid4()
        now = task.created_at

        payload = {
            "request_recorded": True,
            "project_id": task.request.project_id,
            "checkout_id": task.request.checkout_id,
        }

        try:
            with self.database.connect(purpose="task.create") as connection:
                with connection.cursor() as cursor:
                    cursor.execute(
                        f"""
                        INSERT INTO {tasks} (
                            id, parent_task_id, project_id, checkout_id,
                            status, request, plan, state, version,
                            attempt_count, current_attempt_id,
                            created_at, updated_at, completed_at
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s::jsonb,
                            NULL, '{{}}'::jsonb, %s, %s, %s,
                            %s, %s, NULL
                        )
                        """,
                        (
                            str(task.id),
                            str(task.parent_task_id) if task.parent_task_id else None,
                            task.request.project_id,
                            task.request.checkout_id,
                            task.status.value,
                            json.dumps(_request_json(task.request)),
                            task.version,
                            task.attempt_count,
                            (
                                str(task.current_attempt_id)
                                if task.current_attempt_id else None
                            ),
                            task.created_at,
                            task.updated_at,
                        ),
                    )
                    cursor.execute(
                        f"""
                        INSERT INTO {events} (
                            id, task_id, sequence, event_type, actor,
                            from_status, to_status, payload, occurred_at
                        ) VALUES (%s, %s, 1, %s, %s, NULL, %s, %s::jsonb, %s)
                        """,
                        (
                            str(event_id),
                            str(task.id),
                            "task.created",
                            actor,
                            task.status.value,
                            json.dumps(payload),
                            now,
                        ),
                    )
            return task
        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "23505":
                raise DuplicateTaskError(str(task.id)) from exc
            raise

    def list_pending_approvals(self, *, limit: int = 100) -> tuple[TaskRecord, ...]:
        """List the bounded approval queue without exposing unrelated task rows."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        tasks = self._table("frank_tasks")
        with self.database.connect(purpose="task.read") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT id, request, status, created_at, updated_at,
                               version, parent_task_id, attempt_count,
                               current_attempt_id
                        FROM {tasks}
                        WHERE status = %s
                        ORDER BY updated_at, id
                        LIMIT %s""",
                    (TaskStatus.WAITING_FOR_APPROVAL.value, limit),
                )
                rows = cursor.fetchall()
                for row in rows:
                    self._authorize_task_id(cursor, row[0])
        return tuple(_task_from_row(row) for row in rows)

    def list_tasks(
        self, *, limit: int = 100, status: TaskStatus | None = None,
    ) -> tuple[TaskRecord, ...]:
        """List a bounded, newest-first task page after project-scope authorization."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        if status is not None and not isinstance(status, TaskStatus):
            raise TypeError("status must be a TaskStatus or None.")
        tasks = self._table("frank_tasks")
        query = f"""SELECT id, request, status, created_at, updated_at,
                           version, parent_task_id, attempt_count,
                           current_attempt_id
                    FROM {tasks}"""
        parameters: tuple[Any, ...]
        if status is None:
            query += " ORDER BY updated_at DESC, id DESC LIMIT %s"
            parameters = (limit,)
        else:
            query += " WHERE status = %s ORDER BY updated_at DESC, id DESC LIMIT %s"
            parameters = (status.value, limit)
        with self.database.connect(purpose="task.read") as connection:
            with connection.cursor() as cursor:
                cursor.execute(query, parameters)
                rows = cursor.fetchall()
                for row in rows:
                    self._authorize_task_id(cursor, row[0])
        return tuple(_task_from_row(row) for row in rows)

    def get_task(self, task_id: UUID | str) -> TaskRecord:
        tasks = self._table("frank_tasks")
        with self.database.connect(purpose="task.read") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""
                    SELECT id, request, status, created_at, updated_at,
                           version, parent_task_id, attempt_count,
                           current_attempt_id
                    FROM {tasks}
                    WHERE id = %s
                    """,
                    (str(task_id),),
                )
                row = cursor.fetchone()
        if row is None:
            raise TaskNotFoundError(str(task_id))
        return _task_from_row(row)

    def transition(
        self,
        task_id: UUID | str,
        *,
        expected_version: int,
        target: TaskStatus,
        reason: str,
        actor: str = "system",
        explicit_retry: bool = False,
    ) -> TaskRecord:
        """Change task state and append its event atomically."""
        if not reason or not isinstance(reason, str):
            raise ValueError("A transition reason is required.")
        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        now = datetime.now(timezone.utc)

        with self.database.connect(purpose="task.transition") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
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
                    raise TaskNotFoundError(str(task_id))

                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; "
                        f"found {current.version}."
                    )
                if (
                    current.status == TaskStatus.WAITING_FOR_APPROVAL
                    and target == TaskStatus.READY
                ):
                    raise InvalidTaskTransition(
                        "Human approval must be recorded through approve_task()."
                    )

                result = transition_task(
                    current.status,
                    target,
                    reason=reason,
                    actor=actor,
                    explicit_retry=explicit_retry,
                )
                next_version = current.version + 1

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = %s,
                        updated_at = %s,
                        completed_at = %s
                    WHERE id = %s AND version = %s
                    """,
                    (
                        result.current.value,
                        next_version,
                        now,
                        now if target == TaskStatus.COMPLETED else None,
                        str(task_id),
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))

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
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    """,
                    (
                        str(uuid4()),
                        str(task_id),
                        sequence,
                        "task.status_changed",
                        actor,
                        current.status.value,
                        target.value,
                        json.dumps({"reason": reason}),
                        now,
                    ),
                )

        return TaskRecord(
            id=current.id,
            request=current.request,
            status=target,
            created_at=current.created_at,
            updated_at=now,
            version=next_version,
            parent_task_id=current.parent_task_id,
            attempt_count=current.attempt_count,
            current_attempt_id=current.current_attempt_id,
        )

    def schedule_retry(
        self,
        task_id: UUID | str,
        *,
        expected_version: int,
        available_at: datetime,
        reason: str,
        actor: str = "user",
        payload: Mapping[str, Any] | None = None,
    ) -> TaskRecord:
        """Atomically schedule a retry after verifying persisted execution state."""
        if not isinstance(available_at, datetime):
            raise TypeError("available_at must be a datetime")
        if available_at.tzinfo is None or available_at.utcoffset() is None:
            raise ValueError("available_at must be timezone-aware")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A retry reason is required")
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
            raise ValueError("A valid retry actor is required")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("Invalid expected task version")
        if payload is not None and not isinstance(payload, Mapping):
            raise TypeError("Retry event payload must be a mapping")

        event_payload = dict(payload or {})
        forbidden = {
            "password", "secret", "token", "api_key", "apikey",
            "access_token", "refresh_token", "authorization",
            "credential_value", "private_key", "dsn", "connection_string",
        }

        def check_keys(value):
            if isinstance(value, Mapping):
                for key, child in value.items():
                    normalized = str(key).lower().replace("-", "_")
                    if normalized in forbidden:
                        raise ValueError("Sensitive data is not permitted in retry events")
                    check_keys(child)
            elif isinstance(value, (tuple, list)):
                for child in value:
                    check_keys(child)

        check_keys(event_payload)

        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        events = self._table("frank_task_events")
        leases = f"{self._schema}.frank_worker_leases"
        controls = f"{self._schema}.frank_task_controls"
        now = datetime.now(timezone.utc)
        available_at = available_at.astimezone(timezone.utc)

        with self.database.connect(purpose="task.retry.schedule") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                # Lock order: task -> attempt -> lease -> control.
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
                    raise TaskNotFoundError(str(task_id))

                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {current.version}."
                    )
                if current.status != TaskStatus.FAILED:
                    raise RepositoryError("Only failed tasks can be scheduled for retry.")
                if current.current_attempt_id is None or current.attempt_count < 1:
                    raise RepositoryError("Failed task has no persisted current attempt.")

                cursor.execute(
                    f"""
                    SELECT attempt_number, status, failure_category
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(current.current_attempt_id), str(task_id)),
                )
                attempt_row = cursor.fetchone()
                if attempt_row is None:
                    raise RepositoryError("Current execution attempt is missing.")

                attempt_number, attempt_status, failure_category = attempt_row
                if attempt_status != "failed":
                    raise RepositoryError(
                        "Retry requires the persisted current attempt to be FAILED."
                    )
                if attempt_number != current.attempt_count:
                    raise RepositoryError(
                        "Persisted task attempt count does not match its current attempt."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(attempt_number), 0)
                    FROM {attempts}
                    WHERE task_id = %s
                    """,
                    (str(task_id),),
                )
                maximum_attempt = cursor.fetchone()[0]
                if maximum_attempt != current.attempt_count:
                    raise RepositoryError(
                        "Persisted attempt history is inconsistent; retry is blocked."
                    )

                # Even an expired lease must be reconciled before retry scheduling.
                cursor.execute(
                    f"SELECT 1 FROM {leases} WHERE task_id = %s FOR UPDATE",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    raise RepositoryError(
                        "A worker lease still exists; reconcile it before retrying."
                    )

                cursor.execute(
                    f"SELECT 1 FROM {controls} WHERE task_id = %s FOR UPDATE",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    raise RepositoryError(
                        "A pending task control prevents retry scheduling."
                    )

                transition_task(
                    current.status,
                    TaskStatus.READY,
                    reason=reason,
                    actor=actor,
                    explicit_retry=True,
                )

                # Persist only authoritative retry metadata over caller-supplied values.
                event_payload.update({
                    "attempt_id": str(current.current_attempt_id),
                    "attempt_number": attempt_number,
                    "failure_category": failure_category,
                    "available_at": available_at.isoformat(),
                })
                encoded_payload = json.dumps(
                    _json_value(event_payload), allow_nan=False
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        available_at = %s,
                        version = version + 1,
                        updated_at = %s,
                        completed_at = NULL
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.READY.value,
                        available_at,
                        now,
                        str(task_id),
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))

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
                        %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s
                    )
                    """,
                    (
                        str(uuid4()), str(task_id), sequence,
                        "task.status_changed", actor,
                        TaskStatus.FAILED.value, TaskStatus.READY.value,
                        json.dumps({"reason": reason}),
                        now,
                    ),
                )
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
                        str(uuid4()), str(task_id), sequence + 1,
                        "orchestration.retry_scheduled", actor,
                        TaskStatus.READY.value, TaskStatus.READY.value,
                        encoded_payload,
                        now,
                    ),
                )

        return TaskRecord(
            id=current.id,
            request=current.request,
            status=TaskStatus.READY,
            created_at=current.created_at,
            updated_at=now,
            version=expected_version + 1,
            parent_task_id=current.parent_task_id,
            attempt_count=current.attempt_count,
            current_attempt_id=current.current_attempt_id,
        )

    def append_event(
        self,
        task_id: UUID | str,
        *,
        event_type: str,
        payload: Mapping[str, Any] | None = None,
        actor: str = "system",
    ) -> TaskEvent:
        """Append a progress event without changing the task lifecycle state.

        The task row is locked while allocating the sequence number.
        Event insertion and task version update share one transaction.
        """
        if not isinstance(event_type, str) or not re.fullmatch(
            r"[a-z][a-z0-9_.-]{0,95}", event_type
        ):
            raise ValueError("Invalid event type.")
        if event_type.startswith(("authorization.", "worker.", "task_analysis.")):
            raise ValueError(
                "Authorization, worker, and task-analysis event types are reserved for dedicated operations."
            )
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise TypeError("Event payload must be a mapping.")

        forbidden = {
            "password", "secret", "token", "api_key", "apikey",
            "access_token", "refresh_token", "authorization",
            "credential_value", "private_key", "dsn", "connection_string",
        }

        def check_keys(value: Any) -> None:
            if isinstance(value, Mapping):
                for key, child in value.items():
                    normalized = str(key).lower().replace("-", "_")
                    if normalized in forbidden:
                        raise ValueError(
                            f"Sensitive field is not permitted in event payload: {key}"
                        )
                    check_keys(child)
            elif isinstance(value, (tuple, list)):
                for child in value:
                    check_keys(child)

        check_keys(payload)
        safe_payload = _json_value(payload)
        encoded_payload = json.dumps(safe_payload, allow_nan=False)

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        now = datetime.now(timezone.utc)
        event_id = uuid4()

        with self.database.connect(purpose="task.event.append") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""
                    SELECT status, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise TaskNotFoundError(str(task_id))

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
                    UPDATE {tasks}
                    SET version = version + 1, updated_at = %s
                    WHERE id = %s AND version = %s
                    """,
                    (now, str(task_id), task_row[1]),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))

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
                        str(event_id),
                        str(task_id),
                        sequence,
                        event_type,
                        actor,
                        task_row[0],
                        task_row[0],
                        encoded_payload,
                        now,
                    ),
                )

        return TaskEvent(
            id=event_id,
            task_id=UUID(str(task_id)),
            sequence=sequence,
            event_type=event_type,
            actor=actor,
            from_status=TaskStatus(task_row[0]),
            to_status=TaskStatus(task_row[0]),
            payload=safe_payload,
            occurred_at=now,
        )

    def list_events(
        self,
        task_id: UUID | str,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> tuple[TaskEvent, ...]:
        if after_sequence < 0 or not 1 <= limit <= 1000:
            raise ValueError("Invalid event pagination.")
        events = self._table("frank_task_events")
        with self.database.connect(purpose="task.events") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""
                    SELECT id, task_id, sequence, event_type, actor,
                           from_status, to_status, payload, occurred_at
                    FROM {events}
                    WHERE task_id = %s AND sequence > %s
                    ORDER BY sequence ASC
                    LIMIT %s
                    """,
                    (str(task_id), after_sequence, limit),
                )
                rows = cursor.fetchall()
        return tuple(_event_from_row(row) for row in rows)

    def prepare_execution(
        self,
        attempt: ExecutionAttempt,
        *,
        expected_version: int,
        actor: str = "orchestrator",
        reason: str = "execution plan prepared",
        required_analysis_fingerprint: str | None = None,
        required_request_fingerprint: str | None = None,
    ) -> ExecutionAttempt:
        """Atomically persist the first queued attempt and make a task READY.

        Planning and attempt creation must be committed together so a crash
        cannot leave a PLANNING task with an orphaned or undispatchable attempt.
        """
        if not isinstance(attempt, ExecutionAttempt):
            raise TypeError("attempt must be an ExecutionAttempt")
        if attempt.status != AttemptStatus.QUEUED:
            raise ValueError("A prepared execution attempt must be QUEUED")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer")
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
            raise ValueError("Invalid event actor.")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A preparation reason is required.")

        attempts = self._table("frank_execution_attempts")
        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        now = datetime.now(timezone.utc)

        with self.database.connect(purpose="attempt.prepare") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, attempt.task_id)
                cursor.execute(
                    f"""
                    SELECT status, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(attempt.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise TaskNotFoundError(str(attempt.task_id))
                current_status = TaskStatus(task_row[0])
                if task_row[1] != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {task_row[1]}."
                    )
                transition_task(
                    current_status,
                    TaskStatus.READY,
                    reason=reason,
                    actor=actor,
                )
                if (required_analysis_fingerprint is None) != (
                    required_request_fingerprint is None
                ):
                    raise ValueError(
                        "Both task-analysis and request fingerprints are required together"
                    )
                if required_analysis_fingerprint is not None:
                    if not all(
                        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value)
                        for value in (
                            required_analysis_fingerprint,
                            required_request_fingerprint,
                        )
                    ):
                        raise ValueError("Invalid task-analysis approval fingerprint")
                    cursor.execute(
                        f"""SELECT event_type, sequence, payload
                            FROM {events}
                            WHERE task_id = %s
                              AND event_type IN (%s, %s)
                            ORDER BY sequence DESC LIMIT 1""",
                        (
                            str(attempt.task_id),
                            "task_analysis.proposed",
                            "task_analysis.approved",
                        ),
                    )
                    approval_row = cursor.fetchone()
                    if (
                        approval_row is None
                        or approval_row[0] != "task_analysis.approved"
                        or not isinstance(approval_row[2], Mapping)
                    ):
                        raise RepositoryError(
                            "Execution requires a durable task-analysis approval"
                        )
                    approved_payload = approval_row[2]
                    if (
                        approved_payload.get("analysis_fingerprint")
                        != required_analysis_fingerprint
                        or approved_payload.get("request_fingerprint")
                        != required_request_fingerprint
                    ):
                        raise RepositoryError(
                            "Durable task-analysis approval is stale or does not match"
                        )
                if current_status != TaskStatus.PLANNING:
                    raise InvalidTaskTransition(
                        "Execution preparation requires a task in PLANNING state."
                    )

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(attempt_number), 0) + 1
                    FROM {attempts}
                    WHERE task_id = %s
                    """,
                    (str(attempt.task_id),),
                )
                attempt_number = cursor.fetchone()[0]
                metadata = _json_value(attempt.metadata or {})
                validate_no_sensitive_data(metadata, context_label="execution attempt metadata")

                cursor.execute(
                    f"""
                    INSERT INTO {attempts} (
                        id, task_id, attempt_number, status,
                        role_id, harness_id, model_id, metadata,
                        failure_category, started_at, finished_at, created_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s::jsonb, %s, %s, %s, %s
                    )
                    """,
                    (
                        str(attempt.id), str(attempt.task_id), attempt_number,
                        attempt.status.value, attempt.role_id, attempt.harness_id,
                        attempt.model_id, json.dumps(metadata), attempt.failure_category,
                        attempt.started_at, attempt.finished_at, now,
                    ),
                )

                next_version = expected_version + 1
                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s, attempt_count = %s,
                        current_attempt_id = %s, updated_at = %s, version = %s
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.READY.value, attempt_number, str(attempt.id),
                        now, next_version, str(attempt.task_id), expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(attempt.task_id))

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(attempt.task_id),),
                )
                sequence = cursor.fetchone()[0]
                payload = {
                    "attempt_id": str(attempt.id),
                    "attempt_number": attempt_number,
                    "attempt_status": attempt.status.value,
                    "role_id": attempt.role_id,
                    "harness_id": attempt.harness_id,
                    "model_id": attempt.model_id,
                    "reason": reason.strip(),
                }
                validate_no_sensitive_data(payload, context_label="task event")
                cursor.execute(
                    f"""
                    INSERT INTO {events} (
                        id, task_id, sequence, event_type, actor,
                        from_status, to_status, payload, occurred_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                    """,
                    (
                        str(uuid4()), str(attempt.task_id), sequence,
                        "execution.prepared", actor.strip(),
                        TaskStatus.PLANNING.value, TaskStatus.READY.value,
                        json.dumps(payload, allow_nan=False), now,
                    ),
                )

        return attempt

    def create_attempt(self, attempt: ExecutionAttempt) -> ExecutionAttempt:
        """Persist an attempt and its task event atomically."""
        attempts = self._table("frank_execution_attempts")
        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        now = datetime.now(timezone.utc)

        try:
            with self.database.connect(purpose="attempt.create") as connection:
                with connection.cursor() as cursor:
                    self._authorize_task_id(cursor, attempt.task_id)
                    cursor.execute(
                        f"""
                        SELECT status, version
                        FROM {tasks}
                        WHERE id = %s
                        FOR UPDATE
                        """,
                        (str(attempt.task_id),),
                    )
                    task_row = cursor.fetchone()
                    if task_row is None:
                        raise TaskNotFoundError(str(attempt.task_id))

                    cursor.execute(
                        f"""
                        SELECT COALESCE(MAX(attempt_number), 0) + 1
                        FROM {attempts}
                        WHERE task_id = %s
                        """,
                        (str(attempt.task_id),),
                    )
                    attempt_number = cursor.fetchone()[0]

                    cursor.execute(
                        f"""
                        INSERT INTO {attempts} (
                            id, task_id, attempt_number, status,
                            role_id, harness_id, model_id, metadata,
                            failure_category, started_at, finished_at, created_at
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s,
                            %s::jsonb, %s, %s, %s, %s
                        )
                        """,
                        (
                            str(attempt.id),
                            str(attempt.task_id),
                            attempt_number,
                            attempt.status.value,
                            attempt.role_id,
                            attempt.harness_id,
                            attempt.model_id,
                            json.dumps(_json_value(attempt.metadata or {})),
                            attempt.failure_category,
                            attempt.started_at,
                            attempt.finished_at,
                            now,
                        ),
                    )

                    next_version = task_row[1] + 1
                    cursor.execute(
                        f"""
                        UPDATE {tasks}
                        SET attempt_count = %s,
                            current_attempt_id = %s,
                            updated_at = %s,
                            version = %s
                        WHERE id = %s AND version = %s
                        """,
                        (
                            attempt_number,
                            str(attempt.id),
                            now,
                            next_version,
                            str(attempt.task_id),
                            task_row[1],
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise ConcurrentTaskUpdateError(str(attempt.task_id))

                    cursor.execute(
                        f"""
                        SELECT COALESCE(MAX(sequence), 0) + 1
                        FROM {events}
                        WHERE task_id = %s
                        """,
                        (str(attempt.task_id),),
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
                            str(attempt.task_id),
                            sequence,
                            "attempt.created",
                            "system",
                            task_row[0],
                            task_row[0],
                            json.dumps({
                                "attempt_id": str(attempt.id),
                                "attempt_number": attempt_number,
                                "attempt_status": attempt.status.value,
                            }),
                            now,
                        ),
                    )

            return attempt

        except Exception as exc:
            if getattr(exc, "sqlstate", None) == "23505":
                raise DuplicateTaskError(str(attempt.id)) from exc
            raise


    def update_attempt(
        self,
        attempt: ExecutionAttempt,
        *,
        expected_status: AttemptStatus | None = None,
        actor: str = "system",
    ) -> ExecutionAttempt:
        """Update an attempt and append its event atomically."""
        if not isinstance(attempt, ExecutionAttempt):
            raise TypeError("attempt must be an ExecutionAttempt")
        if not isinstance(actor, str) or not actor or len(actor) > 128:
            raise ValueError("Invalid event actor.")

        forbidden = {
            "password", "secret", "token", "api_key", "apikey",
            "access_token", "refresh_token", "authorization",
            "credential_value", "private_key", "dsn", "connection_string",
        }

        def check_keys(value: Any) -> None:
            if isinstance(value, Mapping):
                for key, child in value.items():
                    normalized = str(key).lower().replace("-", "_")
                    if normalized in forbidden:
                        raise ValueError(
                            "Sensitive fields are not permitted in attempt metadata."
                        )
                    check_keys(child)
            elif isinstance(value, (tuple, list)):
                for child in value:
                    check_keys(child)

        check_keys(attempt.metadata or {})
        encoded_metadata = json.dumps(
            _json_value(attempt.metadata or {}),
            allow_nan=False,
        )

        attempts = self._table("frank_execution_attempts")
        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        now = datetime.now(timezone.utc)

        allowed = {
            AttemptStatus.QUEUED: {
                AttemptStatus.QUEUED,
                AttemptStatus.RUNNING,
                AttemptStatus.FAILED,
                AttemptStatus.INTERRUPTED,
                AttemptStatus.CANCELLED,
            },
            AttemptStatus.RUNNING: {
                AttemptStatus.RUNNING,
                AttemptStatus.SUCCEEDED,
                AttemptStatus.FAILED,
                AttemptStatus.INTERRUPTED,
                AttemptStatus.CANCELLED,
            },
            AttemptStatus.INTERRUPTED: {
                AttemptStatus.INTERRUPTED,
                AttemptStatus.RUNNING,
                AttemptStatus.FAILED,
                AttemptStatus.CANCELLED,
            },
            AttemptStatus.SUCCEEDED: {AttemptStatus.SUCCEEDED},
            AttemptStatus.FAILED: {AttemptStatus.FAILED},
            AttemptStatus.CANCELLED: {AttemptStatus.CANCELLED},
        }

        if attempt.finished_at and not attempt.started_at:
            raise ValueError("A finished attempt must have a start time.")
        if (
            attempt.started_at
            and attempt.finished_at
            and attempt.finished_at < attempt.started_at
        ):
            raise ValueError("Invalid attempt timestamps.")

        with self.database.connect(purpose="attempt.update") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, attempt.task_id)
                # Lock task first, matching the repository's task-first
                # transaction ordering.
                cursor.execute(
                    f"""
                    SELECT status, version
                    FROM {tasks}
                    WHERE id = %s
                    FOR UPDATE
                    """,
                    (str(attempt.task_id),),
                )
                task_row = cursor.fetchone()
                if task_row is None:
                    raise TaskNotFoundError(str(attempt.task_id))

                cursor.execute(
                    f"""
                    SELECT status
                    FROM {attempts}
                    WHERE id = %s AND task_id = %s
                    FOR UPDATE
                    """,
                    (str(attempt.id), str(attempt.task_id)),
                )
                row = cursor.fetchone()
                if row is None:
                    raise RepositoryError(
                        f"Attempt not found: {attempt.id}"
                    )

                current_status = AttemptStatus(row[0])
                if (
                    expected_status is not None
                    and current_status != expected_status
                ):
                    raise ConcurrentTaskUpdateError(
                        f"Expected attempt status {expected_status.value}; "
                        f"found {current_status.value}."
                    )

                if attempt.status not in allowed[current_status]:
                    raise RepositoryError(
                        f"Invalid attempt transition: "
                        f"{current_status.value} -> {attempt.status.value}"
                    )

                cursor.execute(
                    f"""
                    UPDATE {attempts}
                    SET status = %s,
                        role_id = %s,
                        harness_id = %s,
                        model_id = %s,
                        metadata = %s::jsonb,
                        failure_category = %s,
                        started_at = %s,
                        finished_at = %s
                    WHERE id = %s AND task_id = %s
                    """,
                    (
                        attempt.status.value,
                        attempt.role_id,
                        attempt.harness_id,
                        attempt.model_id,
                        encoded_metadata,
                        attempt.failure_category,
                        attempt.started_at,
                        attempt.finished_at,
                        str(attempt.id),
                        str(attempt.task_id),
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(attempt.id))

                cursor.execute(
                    f"""
                    SELECT COALESCE(MAX(sequence), 0) + 1
                    FROM {events}
                    WHERE task_id = %s
                    """,
                    (str(attempt.task_id),),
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
                        str(attempt.task_id),
                        sequence,
                        (
                            "attempt.status_changed"
                            if current_status != attempt.status
                            else "attempt.updated"
                        ),
                        actor,
                        task_row[0],
                        task_row[0],
                        json.dumps(
                            {
                                "attempt_id": str(attempt.id),
                                "from_status": current_status.value,
                                "to_status": attempt.status.value,
                                "harness_id": attempt.harness_id,
                            },
                            allow_nan=False,
                        ),
                        now,
                    ),
                )

                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET version = version + 1,
                        updated_at = %s
                    WHERE id = %s AND version = %s
                    """,
                    (now, str(attempt.task_id), task_row[1]),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(attempt.task_id))

        return attempt

    def _require_artifact_authorization(self, cursor, task_id: UUID | str) -> None:
        if self._project_authorization is None:
            raise RepositoryError("Artifact access requires a configured project authorization resolver.")
        self._authorize_task_id(cursor, task_id)

    def save_execution_artifacts(self, task_id, attempt_id, artifacts, *, status):
        from integrations.artifacts import HarnessArtifact, MAX_ARTIFACTS_PER_EXECUTION, MAX_ARTIFACT_TOTAL_BYTES, validate_artifact_content
        terminal = {AttemptStatus.SUCCEEDED, AttemptStatus.FAILED, AttemptStatus.INTERRUPTED, AttemptStatus.CANCELLED}
        if status not in terminal:
            raise ValueError("Artifacts may be stored only for terminal attempts.")
        if not isinstance(artifacts, tuple) or len(artifacts) > MAX_ARTIFACTS_PER_EXECUTION:
            raise ValueError("Invalid or excessive artifact set.")
        checked = []
        seen = set()
        total = 0
        for artifact, content in artifacts:
            if not isinstance(artifact, HarnessArtifact) or artifact.artifact_id in seen:
                raise ValueError("Invalid or duplicate artifact metadata.")
            validate_artifact_content(artifact, content)
            seen.add(artifact.artifact_id)
            total += artifact.size_bytes
            if total > MAX_ARTIFACT_TOTAL_BYTES:
                raise ValueError("Execution artifact total size exceeds the allowed limit.")
            checked.append((artifact, content))
        if not checked:
            return ()
        attempts = self._table("frank_execution_attempts")
        stored = self._table("frank_execution_artifacts")
        now = datetime.now(timezone.utc)
        with self.database.connect(purpose="execution_artifact.save") as connection:
            with connection.cursor() as cursor:
                self._require_artifact_authorization(cursor, task_id)
                cursor.execute(f"SELECT status FROM {attempts} WHERE id = %s AND task_id = %s FOR UPDATE", (str(attempt_id), str(task_id)))
                row = cursor.fetchone()
                if row is None:
                    raise TaskNotFoundError(str(attempt_id))
                if row[0] != status.value:
                    raise RepositoryError("Artifact status does not match the persisted attempt.")
                cursor.execute(f"SELECT COUNT(*), COALESCE(SUM(size_bytes), 0) FROM {stored} WHERE attempt_id = %s", (str(attempt_id),))
                count, size = cursor.fetchone()
                new_items = []
                for artifact, content in checked:
                    cursor.execute(f"SELECT task_id,name,media_type,size_bytes,sha256,content FROM {stored} WHERE attempt_id=%s AND artifact_id=%s", (str(attempt_id), artifact.artifact_id))
                    prior = cursor.fetchone()
                    if prior is None:
                        new_items.append((artifact, content))
                        continue
                    expected = (str(task_id), artifact.name, artifact.media_type, artifact.size_bytes, artifact.sha256, content)
                    actual = (str(prior[0]), prior[1], prior[2], prior[3], prior[4], bytes(prior[5]))
                    if actual != expected:
                        raise RepositoryError("Artifact ID conflicts with previously stored content.")
                new_bytes = sum(item.size_bytes for item, _ in new_items)
                if count + len(new_items) > MAX_ARTIFACTS_PER_EXECUTION or size + new_bytes > MAX_ARTIFACT_TOTAL_BYTES:
                    raise RepositoryError("Execution artifact limits exceeded.")
                for artifact, content in new_items:
                    cursor.execute(f"INSERT INTO {stored} (task_id, attempt_id, artifact_id, name, media_type, size_bytes, sha256, content, created_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)", (str(task_id), str(attempt_id), artifact.artifact_id, artifact.name, artifact.media_type, artifact.size_bytes, artifact.sha256, content, now))
        return tuple(item[0] for item in checked)

    def list_execution_artifacts(self, task_id, attempt_id):
        from integrations.artifacts import HarnessArtifact
        table = self._table("frank_execution_artifacts")
        attempts = self._table("frank_execution_attempts")
        terminal = {"succeeded", "failed", "interrupted", "cancelled"}
        with self.database.connect(purpose="execution_artifact.list") as connection:
            with connection.cursor() as cursor:
                self._require_artifact_authorization(cursor, task_id)
                cursor.execute(f"SELECT status FROM {attempts} WHERE id=%s AND task_id=%s", (str(attempt_id), str(task_id)))
                row = cursor.fetchone()
                if row is None:
                    raise TaskNotFoundError(str(attempt_id))
                if row[0] not in terminal:
                    raise RepositoryError("Artifacts are unavailable for nonterminal attempts.")
                cursor.execute(f"SELECT artifact_id,name,media_type,size_bytes,sha256 FROM {table} WHERE task_id=%s AND attempt_id=%s ORDER BY name,artifact_id", (str(task_id), str(attempt_id)))
                rows = cursor.fetchall()
        return tuple(HarnessArtifact(*row) for row in rows)

    def get_execution_artifact(self, task_id, attempt_id, artifact_id):
        from integrations.artifacts import HarnessArtifact, validate_artifact_content
        table = self._table("frank_execution_artifacts")
        attempts = self._table("frank_execution_attempts")
        with self.database.connect(purpose="execution_artifact.read") as connection:
            with connection.cursor() as cursor:
                self._require_artifact_authorization(cursor, task_id)
                cursor.execute(f"SELECT status FROM {attempts} WHERE id=%s AND task_id=%s", (str(attempt_id), str(task_id)))
                status_row = cursor.fetchone()
                if status_row is None:
                    raise TaskNotFoundError(str(attempt_id))
                if status_row[0] not in {"succeeded", "failed", "interrupted", "cancelled"}:
                    raise RepositoryError("Artifacts are unavailable for nonterminal attempts.")
                cursor.execute(f"SELECT artifact_id,name,media_type,size_bytes,sha256,content FROM {table} WHERE task_id=%s AND attempt_id=%s AND artifact_id=%s", (str(task_id), str(attempt_id), artifact_id))
                row = cursor.fetchone()
        if row is None:
            return None
        artifact = HarnessArtifact(*row[:5])
        content = bytes(row[5])
        validate_artifact_content(artifact, content)
        return artifact, content

    def save_execution_result(
        self, task_id: UUID | str, attempt_id: UUID | str, output: str,
        *, status: AttemptStatus,
    ) -> TaskExecutionResult:
        """Persist bounded output returned by the adapter's redacted sink."""
        if not isinstance(output, str):
            raise TypeError("Execution output must be text.")
        if len(output) > 1_000_000:
            raise ValueError("Execution output exceeds the storage limit.")
        terminal = {
            AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
            AttemptStatus.INTERRUPTED, AttemptStatus.CANCELLED,
        }
        if status not in terminal:
            raise ValueError("Execution results may be stored only for terminal attempts.")
        attempts = self._table("frank_execution_attempts")
        results = self._table("frank_execution_results")
        now = datetime.now(timezone.utc)
        with self.database.connect(purpose="execution_result.save") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"SELECT status FROM {attempts} WHERE id = %s AND task_id = %s FOR UPDATE",
                    (str(attempt_id), str(task_id)),
                )
                row = cursor.fetchone()
                if row is None:
                    raise TaskNotFoundError(str(attempt_id))
                if row[0] != status.value:
                    raise RepositoryError(
                        "Execution result status does not match the persisted attempt."
                    )
                cursor.execute(
                    f"""INSERT INTO {results} AS stored
                        (task_id, attempt_id, status, output, created_at)
                        VALUES (%s, %s, %s, %s, %s)
                        ON CONFLICT (attempt_id) DO UPDATE SET
                            status = EXCLUDED.status,
                            output = EXCLUDED.output,
                            created_at = EXCLUDED.created_at
                        WHERE stored.task_id = EXCLUDED.task_id""",
                    (str(task_id), str(attempt_id), status.value, output, now),
                )
                if cursor.rowcount != 1:
                    raise RepositoryError("Execution result conflicts with another task.")
        return TaskExecutionResult(
            task_id=str(task_id), attempt_id=str(attempt_id),
            status=status, output=output, created_at=now,
        )

    def get_execution_result(
        self, task_id: UUID | str, attempt_id: UUID | str
    ) -> TaskExecutionResult | None:
        results = self._table("frank_execution_results")
        with self.database.connect(purpose="execution_result.read") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""SELECT task_id, attempt_id, status, output, created_at
                        FROM {results} WHERE task_id = %s AND attempt_id = %s""",
                    (str(task_id), str(attempt_id)),
                )
                row = cursor.fetchone()
        if row is None:
            return None
        return TaskExecutionResult(
            task_id=str(row[0]), attempt_id=str(row[1]),
            status=AttemptStatus(row[2]), output=row[3], created_at=row[4],
        )

    def get_broker_execution_snapshot(
        self, task_id: UUID | str, attempt_id: UUID | str
    ) -> tuple[TaskRecord | None, ExecutionAttempt | None]:
        """Read task/current-attempt identity from one database statement.

        The broker context factory must not combine independently-read task and
        attempt snapshots: a retry or task transition between reads could bind
        a request to stale execution identity.
        """
        tasks = self._table("frank_tasks")
        attempts = self._table("frank_execution_attempts")
        with self.database.connect(purpose="broker.context.snapshot") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""
                    SELECT
                        t.id, t.request, t.status, t.created_at, t.updated_at,
                        t.version, t.parent_task_id, t.attempt_count,
                        t.current_attempt_id,
                        a.id, a.task_id, a.status, a.role_id, a.harness_id,
                        a.model_id, a.started_at, a.finished_at,
                        a.failure_category, a.metadata
                    FROM {tasks} AS t
                    LEFT JOIN {attempts} AS a
                      ON a.id = %s AND a.task_id = t.id
                    WHERE t.id = %s
                    """,
                    (str(attempt_id), str(task_id)),
                )
                row = cursor.fetchone()
        if row is None:
            return None, None
        task = _task_from_row(row[:9])
        attempt = (
            _attempt_from_row(row[9:19])
            if row[9] is not None
            else None
        )
        return task, attempt

    def get_attempts(
        self, task_id: UUID | str
    ) -> tuple[ExecutionAttempt, ...]:
        attempts = self._table("frank_execution_attempts")
        with self.database.connect(purpose="attempt.list") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""
                    SELECT id, task_id, status, role_id, harness_id,
                           model_id, started_at, finished_at,
                           failure_category, metadata
                    FROM {attempts}
                    WHERE task_id = %s
                    ORDER BY attempt_number ASC
                    """,
                    (str(task_id),),
                )
                rows = cursor.fetchall()
        return tuple(_attempt_from_row(row) for row in rows)

    def record_task_analysis(
        self,
        task_id: UUID | str,
        analysis: TaskAnalysis,
        *,
        expected_version: int,
        actor: str,
    ) -> TaskEvent:
        """Persist an advisory proposal without changing task lifecycle or authorization."""
        if not isinstance(analysis, TaskAnalysis):
            raise TypeError("analysis must be a TaskAnalysis")
        if not isinstance(actor, str) or not actor.strip() or len(actor) > 128:
            raise ValueError("Invalid analysis actor")
        if isinstance(expected_version, bool) or not isinstance(expected_version, int) or expected_version < 0:
            raise ValueError("expected_version must be a non-negative integer")

        tasks = self._table("frank_tasks")
        now = datetime.now(timezone.utc)
        with self.database.connect(purpose="task.analysis.propose") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""SELECT id, request, status, created_at, updated_at,
                               version, parent_task_id, attempt_count,
                               current_attempt_id
                        FROM {tasks} WHERE id = %s FOR UPDATE""",
                    (str(task_id),),
                )
                row = cursor.fetchone()
                if row is None:
                    raise TaskNotFoundError(str(task_id))
                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {current.version}."
                    )
                validate_task_analysis(current.request, analysis)
                payload = {
                    "schema_version": 1,
                    "analysis_fingerprint": task_analysis_fingerprint(analysis),
                    "request_fingerprint": task_request_fingerprint(current.request),
                    "suggested_task_type": analysis.suggested_task_type,
                    "suggested_capabilities": list(analysis.suggested_capabilities),
                    "acceptance_criteria": list(analysis.acceptance_criteria),
                    "evidence": [
                        {
                            "source_field": item.source_field,
                            "excerpt": item.excerpt,
                            "start": item.start,
                            "end": item.end,
                        }
                        for item in analysis.evidence
                    ],
                    "confidence": analysis.confidence,
                    "analyzer_id": analysis.analyzer_id,
                }
                validate_no_sensitive_data(payload, context_label="task analysis event")
                cursor.execute(
                    f"""UPDATE {tasks}
                        SET version = version + 1, updated_at = %s
                        WHERE id = %s AND version = %s""",
                    (now, str(task_id), expected_version),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))
                seq = self._next_event_sequence(cursor, task_id)
                self._insert_event(
                    cursor, task_id=task_id, sequence=seq,
                    event_type="task_analysis.proposed", actor=actor.strip(),
                    from_status=current.status, to_status=current.status,
                    payload=payload, occurred_at=now,
                )
        return TaskEvent(
            task_id=UUID(str(task_id)), sequence=seq,
            event_type="task_analysis.proposed", actor=actor.strip(),
            from_status=current.status, to_status=current.status,
            payload=payload, occurred_at=now,
        )

    def approve_task_analysis(
        self,
        task_id: UUID | str,
        analysis: TaskAnalysis,
        approval: ApprovedTaskAnalysis,
        *,
        expected_version: int,
    ) -> TaskEvent:
        """Atomically approve the latest persisted analysis without authorizing execution."""
        if not isinstance(analysis, TaskAnalysis):
            raise TypeError("analysis must be a TaskAnalysis")
        if not isinstance(approval, ApprovedTaskAnalysis):
            raise TypeError("approval must be an ApprovedTaskAnalysis")
        authenticated_principal = (
            self._resolve_approval_principal(approval.approved_by)
            if self._require_authenticated_approvals else None
        )
        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        now = datetime.now(timezone.utc)
        with self.database.connect(purpose="task.analysis.approve") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
                cursor.execute(
                    f"""SELECT id, request, status, created_at, updated_at,
                               version, parent_task_id, attempt_count,
                               current_attempt_id
                        FROM {tasks} WHERE id = %s FOR UPDATE""",
                    (str(task_id),),
                )
                row = cursor.fetchone()
                if row is None:
                    raise TaskNotFoundError(str(task_id))
                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {current.version}."
                    )
                validate_approved_task_analysis(current.request, analysis, approval)
                cursor.execute(
                    f"""SELECT payload FROM {events}
                        WHERE task_id = %s AND event_type = %s
                        ORDER BY sequence DESC LIMIT 1""",
                    (str(task_id), "task_analysis.proposed"),
                )
                proposal_row = cursor.fetchone()
                if proposal_row is None or not isinstance(proposal_row[0], Mapping):
                    raise RepositoryError("No persisted task-analysis proposal exists")
                proposal = proposal_row[0]
                if (
                    proposal.get("request_fingerprint") != task_request_fingerprint(current.request)
                    or proposal.get("analysis_fingerprint") != task_analysis_fingerprint(analysis)
                ):
                    raise RepositoryError("Task-analysis proposal is stale or does not match approval")
                payload = approval.to_event_payload()
                if authenticated_principal is not None:
                    payload["authenticated_principal"] = authenticated_principal.to_audit_payload()
                validate_no_sensitive_data(payload, context_label="approved task analysis")
                cursor.execute(
                    f"""UPDATE {tasks}
                        SET version = version + 1, updated_at = %s
                        WHERE id = %s AND version = %s""",
                    (now, str(task_id), expected_version),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))
                seq = self._next_event_sequence(cursor, task_id)
                self._insert_event(
                    cursor, task_id=task_id, sequence=seq,
                    event_type="task_analysis.approved", actor=approval.approved_by,
                    from_status=current.status, to_status=current.status,
                    payload=payload, occurred_at=now,
                )
        return TaskEvent(
            task_id=UUID(str(task_id)), sequence=seq,
            event_type="task_analysis.approved", actor=approval.approved_by,
            from_status=current.status, to_status=current.status,
            payload=payload, occurred_at=now,
        )

    def _next_event_sequence(self, cursor: Any, task_id: UUID | str) -> int:
        events = self._table("frank_task_events")
        cursor.execute(
            f"""
            SELECT COALESCE(MAX(sequence), 0) + 1
            FROM {events}
            WHERE task_id = %s
            """,
            (str(task_id),),
        )
        return int(cursor.fetchone()[0])

    def _insert_event(
        self,
        cursor: Any,
        *,
        task_id: UUID | str,
        sequence: int,
        event_type: str,
        actor: str,
        from_status: TaskStatus | None,
        to_status: TaskStatus | None,
        payload: Mapping[str, Any],
        occurred_at: datetime,
    ) -> None:
        validate_no_sensitive_data(payload, context_label="task event")
        events = self._table("frank_task_events")
        cursor.execute(
            f"""
            INSERT INTO {events} (
                id, task_id, sequence, event_type, actor,
                from_status, to_status, payload, occurred_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
            """,
            (
                str(uuid4()),
                str(task_id),
                sequence,
                event_type,
                actor,
                from_status.value if from_status is not None else None,
                to_status.value if to_status is not None else None,
                json.dumps(dict(payload), allow_nan=False),
                occurred_at,
            ),
        )

    def record_approval_required(
        self,
        task_id: UUID | str,
        *,
        expected_version: int,
        decision: AuthorizationDecision,
        actor: str = "orchestrator",
    ) -> TaskRecord:
        """Atomically move a READY task to WAITING_FOR_APPROVAL and record evidence."""
        if not isinstance(decision, AuthorizationDecision):
            raise TypeError("decision must be an AuthorizationDecision.")
        if decision.outcome != AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
            raise ValueError(
                "record_approval_required requires REQUIRES_HUMAN_APPROVAL outcome."
            )

        tasks = self._table("frank_tasks")
        leases = f"{self._schema}.frank_worker_leases"
        now = datetime.now(timezone.utc)

        with self.database.connect(purpose="task.approval.request") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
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
                    raise TaskNotFoundError(str(task_id))

                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {current.version}."
                    )

                cursor.execute(
                    f"SELECT 1 FROM {leases} WHERE task_id = %s FOR UPDATE",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    raise RepositoryError(
                        "Cannot request approval while a worker lease exists."
                    )

                transition_task(
                    current.status,
                    TaskStatus.WAITING_FOR_APPROVAL,
                    reason=decision.reason or "Human approval required.",
                    actor=actor,
                )

                next_version = current.version + 1
                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = %s,
                        updated_at = %s
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.WAITING_FOR_APPROVAL.value,
                        next_version,
                        now,
                        str(task_id),
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))

                seq = self._next_event_sequence(cursor, task_id)
                self._insert_event(
                    cursor,
                    task_id=task_id,
                    sequence=seq,
                    event_type="authorization.approval_requested",
                    actor=actor,
                    from_status=current.status,
                    to_status=TaskStatus.WAITING_FOR_APPROVAL,
                    payload={
                        "outcome": decision.outcome.value,
                        "requirements": list(current.request.authorization_requirements),
                        "approval_required_requirements": list(
                            decision.approval_required_requirements
                        ),
                        "policy_context_fingerprint": decision.policy_context_fingerprint,
                        "policy_reference": decision.policy_reference,
                        "reason": decision.reason,
                        "task_version": current.version,
                    },
                    occurred_at=now,
                )

        return TaskRecord(
            id=current.id,
            request=current.request,
            status=TaskStatus.WAITING_FOR_APPROVAL,
            created_at=current.created_at,
            updated_at=now,
            version=next_version,
            parent_task_id=current.parent_task_id,
            attempt_count=current.attempt_count,
            current_attempt_id=current.current_attempt_id,
        )

    def record_authorization_failure(
        self,
        task_id: UUID | str,
        *,
        expected_version: int,
        decision: AuthorizationDecision,
        actor: str = "orchestrator",
    ) -> TaskRecord:
        """Atomically fail a READY task when authorization is denied or unknown."""
        if not isinstance(decision, AuthorizationDecision):
            raise TypeError("decision must be an AuthorizationDecision.")
        if decision.outcome not in (
            AuthorizationOutcome.DENIED,
            AuthorizationOutcome.UNKNOWN,
        ):
            raise ValueError(
                "record_authorization_failure requires DENIED or UNKNOWN outcome."
            )

        tasks = self._table("frank_tasks")
        leases = f"{self._schema}.frank_worker_leases"
        now = datetime.now(timezone.utc)
        event_type = (
            "authorization.denied"
            if decision.outcome == AuthorizationOutcome.DENIED
            else "authorization.unknown"
        )

        with self.database.connect(purpose="task.authorization.fail") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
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
                    raise TaskNotFoundError(str(task_id))

                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {current.version}."
                    )

                cursor.execute(
                    f"SELECT 1 FROM {leases} WHERE task_id = %s FOR UPDATE",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    raise RepositoryError(
                        "Cannot fail authorization while a worker lease exists."
                    )

                transition_task(
                    current.status,
                    TaskStatus.FAILED,
                    reason=decision.reason or f"Authorization {decision.outcome.value}.",
                    actor=actor,
                )

                next_version = current.version + 1
                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = %s,
                        updated_at = %s
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.FAILED.value,
                        next_version,
                        now,
                        str(task_id),
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))

                seq = self._next_event_sequence(cursor, task_id)
                self._insert_event(
                    cursor,
                    task_id=task_id,
                    sequence=seq,
                    event_type=event_type,
                    actor=actor,
                    from_status=current.status,
                    to_status=TaskStatus.FAILED,
                    payload={
                        "outcome": decision.outcome.value,
                        "requirements": list(current.request.authorization_requirements),
                        "denied_requirements": list(decision.denied_requirements),
                        "unknown_requirements": list(decision.unknown_requirements),
                        "policy_context_fingerprint": decision.policy_context_fingerprint,
                        "policy_reference": decision.policy_reference,
                        "reason": decision.reason,
                        "task_version": current.version,
                    },
                    occurred_at=now,
                )

        return TaskRecord(
            id=current.id,
            request=current.request,
            status=TaskStatus.FAILED,
            created_at=current.created_at,
            updated_at=now,
            version=next_version,
            parent_task_id=current.parent_task_id,
            attempt_count=current.attempt_count,
            current_attempt_id=current.current_attempt_id,
        )

    def approve_task(
        self,
        task_id: UUID | str,
        *,
        expected_version: int,
        evidence: ApprovalEvidence,
        expected_policy_context_fingerprint: str | None = None,
    ) -> TaskRecord:
        """Atomically record human approval and transition WAITING_FOR_APPROVAL -> READY."""
        if not isinstance(evidence, ApprovalEvidence):
            raise TypeError("evidence must be an ApprovalEvidence.")
        authenticated_principal = (
            self._resolve_approval_principal(evidence.approver_id)
            if self._require_authenticated_approvals else None
        )
        payload = evidence.to_payload()
        if authenticated_principal is not None:
            payload["authenticated_principal"] = authenticated_principal.to_audit_payload()
        validate_no_sensitive_data(payload, context_label="approval evidence")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = f"{self._schema}.frank_worker_leases"
        now = datetime.now(timezone.utc)

        with self.database.connect(purpose="task.approve") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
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
                    raise TaskNotFoundError(str(task_id))

                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {current.version}."
                    )

                if current.status != TaskStatus.WAITING_FOR_APPROVAL:
                    raise InvalidTaskTransition(
                        f"Cannot approve task in status '{current.status.value}'."
                    )

                task_reqs = current.request.authorization_requirements
                if (
                    set(evidence.requirements_covered) != set(task_reqs)
                    or len(evidence.requirements_covered) != len(task_reqs)
                ):
                    raise RepositoryError(
                        "Approval requirements do not match current task requirements."
                    )

                if (
                    expected_policy_context_fingerprint is not None
                    and evidence.policy_context_fingerprint
                    != expected_policy_context_fingerprint
                ):
                    raise RepositoryError(
                        "Approval policy-context fingerprint does not match current policy context."
                    )

                cursor.execute(
                    f"""SELECT payload FROM {events}
                        WHERE task_id = %s AND event_type = %s
                        ORDER BY sequence DESC LIMIT 1""",
                    (str(task_id), "authorization.approval_requested"),
                )
                req_row = cursor.fetchone()
                if req_row is None or not isinstance(req_row[0], Mapping):
                    raise RepositoryError("Cannot approve task: approval-request evidence is missing or malformed.")
                req_payload = req_row[0]
                requested_reqs = req_payload.get("requirements")
                requested_approval_reqs = req_payload.get("approval_required_requirements")
                req_fp = req_payload.get("policy_context_fingerprint")
                req_policy = req_payload.get("policy_reference")
                req_version = req_payload.get("task_version")
                if (
                    req_payload.get("outcome") != AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL.value
                    or not isinstance(requested_reqs, list)
                    or len(requested_reqs) != len(task_reqs)
                    or set(requested_reqs) != set(task_reqs)
                    or not isinstance(requested_approval_reqs, list)
                    or not requested_approval_reqs
                    or any(not isinstance(item, str) or not item for item in requested_approval_reqs)
                    or len(set(requested_approval_reqs)) != len(requested_approval_reqs)
                    or not set(requested_approval_reqs).issubset(set(task_reqs))
                    or not isinstance(req_fp, str) or not req_fp.strip()
                    or not isinstance(req_policy, str) or not req_policy.strip()
                    or isinstance(req_version, bool)
                    or not isinstance(req_version, int)
                    or req_version < 0
                    or req_version >= expected_version
                ):
                    raise RepositoryError("Cannot approve task: approval-request evidence failed validation.")
                if req_fp != evidence.policy_context_fingerprint:
                    raise RepositoryError("Stale approval: policy-context fingerprint changed since request.")
                if (
                    expected_policy_context_fingerprint is not None
                    and req_fp != expected_policy_context_fingerprint
                ):
                    raise RepositoryError("Stale approval: current policy-context fingerprint does not match request.")

                cursor.execute(
                    f"SELECT 1 FROM {leases} WHERE task_id = %s FOR UPDATE",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    raise RepositoryError(
                        "Cannot approve task while a worker lease exists."
                    )

                transition_task(
                    current.status,
                    TaskStatus.READY,
                    reason=evidence.reason or "Human approval granted.",
                    actor=evidence.approver_id,
                )

                next_version = current.version + 1
                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = %s,
                        updated_at = %s
                    WHERE id = %s AND version = %s
                    """,
                    (
                        TaskStatus.READY.value,
                        next_version,
                        now,
                        str(task_id),
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))

                payload["task_version"] = current.version
                seq = self._next_event_sequence(cursor, task_id)
                self._insert_event(
                    cursor,
                    task_id=task_id,
                    sequence=seq,
                    event_type="authorization.approved",
                    actor=evidence.approver_id,
                    from_status=current.status,
                    to_status=TaskStatus.READY,
                    payload=payload,
                    occurred_at=now,
                )

        return TaskRecord(
            id=current.id,
            request=current.request,
            status=TaskStatus.READY,
            created_at=current.created_at,
            updated_at=now,
            version=next_version,
            parent_task_id=current.parent_task_id,
            attempt_count=current.attempt_count,
            current_attempt_id=current.current_attempt_id,
        )

    def reject_task(
        self,
        task_id: UUID | str,
        *,
        expected_version: int,
        evidence: RejectionEvidence,
        target_status: TaskStatus = TaskStatus.CANCELLED,
    ) -> TaskRecord:
        """Atomically record human rejection and transition WAITING_FOR_APPROVAL -> CANCELLED/FAILED."""
        if not isinstance(evidence, RejectionEvidence):
            raise TypeError("evidence must be a RejectionEvidence.")
        if target_status not in (TaskStatus.CANCELLED, TaskStatus.FAILED):
            raise ValueError(
                "Rejection target_status must be CANCELLED or FAILED."
            )
        authenticated_principal = (
            self._resolve_approval_principal(evidence.approver_id)
            if self._require_authenticated_approvals else None
        )
        payload = evidence.to_payload()
        if authenticated_principal is not None:
            payload["authenticated_principal"] = authenticated_principal.to_audit_payload()
        validate_no_sensitive_data(payload, context_label="rejection evidence")

        tasks = self._table("frank_tasks")
        events = self._table("frank_task_events")
        leases = f"{self._schema}.frank_worker_leases"
        now = datetime.now(timezone.utc)

        with self.database.connect(purpose="task.reject") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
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
                    raise TaskNotFoundError(str(task_id))

                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {current.version}."
                    )

                if current.status != TaskStatus.WAITING_FOR_APPROVAL:
                    raise InvalidTaskTransition(
                        f"Cannot reject task in status '{current.status.value}'."
                    )

                task_reqs = current.request.authorization_requirements
                if (
                    set(evidence.requirements_rejected) != set(task_reqs)
                    or len(evidence.requirements_rejected) != len(task_reqs)
                ):
                    raise RepositoryError(
                        "Rejection requirements do not match current task requirements."
                    )

                cursor.execute(
                    f"""SELECT payload FROM {events}
                        WHERE task_id = %s AND event_type = %s
                        ORDER BY sequence DESC LIMIT 1""",
                    (str(task_id), "authorization.approval_requested"),
                )
                req_row = cursor.fetchone()
                if req_row is None or not isinstance(req_row[0], Mapping):
                    raise RepositoryError("Cannot reject task: approval-request evidence is missing or malformed.")
                req_payload = req_row[0]
                requested_reqs = req_payload.get("requirements")
                requested_approval_reqs = req_payload.get("approval_required_requirements")
                req_fp = req_payload.get("policy_context_fingerprint")
                req_policy = req_payload.get("policy_reference")
                req_version = req_payload.get("task_version")
                if (
                    req_payload.get("outcome") != AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL.value
                    or not isinstance(requested_reqs, list)
                    or len(requested_reqs) != len(task_reqs)
                    or set(requested_reqs) != set(task_reqs)
                    or not isinstance(requested_approval_reqs, list)
                    or not requested_approval_reqs
                    or any(not isinstance(item, str) or not item for item in requested_approval_reqs)
                    or len(set(requested_approval_reqs)) != len(requested_approval_reqs)
                    or not set(requested_approval_reqs).issubset(set(task_reqs))
                    or not isinstance(req_fp, str) or not req_fp.strip()
                    or not isinstance(req_policy, str) or not req_policy.strip()
                    or isinstance(req_version, bool)
                    or not isinstance(req_version, int)
                    or req_version < 0
                    or req_version >= expected_version
                ):
                    raise RepositoryError("Cannot reject task: approval-request evidence failed validation.")
                if req_fp != evidence.policy_context_fingerprint:
                    raise RepositoryError("Rejection evidence does not match the pending approval request fingerprint.")

                cursor.execute(
                    f"SELECT 1 FROM {leases} WHERE task_id = %s FOR UPDATE",
                    (str(task_id),),
                )
                if cursor.fetchone() is not None:
                    raise RepositoryError(
                        "Cannot reject task while a worker lease exists."
                    )

                transition_task(
                    current.status,
                    target_status,
                    reason=evidence.reason or "Human approval rejected.",
                    actor=evidence.approver_id,
                )

                next_version = current.version + 1
                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET status = %s,
                        version = %s,
                        updated_at = %s
                    WHERE id = %s AND version = %s
                    """,
                    (
                        target_status.value,
                        next_version,
                        now,
                        str(task_id),
                        expected_version,
                    ),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))

                payload["task_version"] = current.version
                seq = self._next_event_sequence(cursor, task_id)
                self._insert_event(
                    cursor,
                    task_id=task_id,
                    sequence=seq,
                    event_type="authorization.rejected",
                    actor=evidence.approver_id,
                    from_status=current.status,
                    to_status=target_status,
                    payload=payload,
                    occurred_at=now,
                )

        return TaskRecord(
            id=current.id,
            request=current.request,
            status=target_status,
            created_at=current.created_at,
            updated_at=now,
            version=next_version,
            parent_task_id=current.parent_task_id,
            attempt_count=current.attempt_count,
            current_attempt_id=current.current_attempt_id,
        )

    def revoke_authorization(
        self,
        task_id: UUID | str,
        *,
        expected_version: int,
        actor: str,
        reason: str,
        policy_reference: str = "manual-revocation",
    ) -> TaskRecord:
        """Atomically record authorization revocation and increment task version."""
        trimmed_actor = validate_approver_identity(actor)
        authenticated_principal = (
            self._resolve_approval_principal(trimmed_actor)
            if self._require_authenticated_approvals else None
        )
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A non-empty revocation reason is required.")
        if not isinstance(policy_reference, str) or not policy_reference.strip():
            raise ValueError("A non-empty policy_reference is required.")

        tasks = self._table("frank_tasks")
        now = datetime.now(timezone.utc)

        with self.database.connect(purpose="task.authorization.revoke") as connection:
            with connection.cursor() as cursor:
                self._authorize_task_id(cursor, task_id)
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
                    raise TaskNotFoundError(str(task_id))

                current = _task_from_row(row)
                if current.version != expected_version:
                    raise ConcurrentTaskUpdateError(
                        f"Expected version {expected_version}; found {current.version}."
                    )

                next_version = current.version + 1
                cursor.execute(
                    f"""
                    UPDATE {tasks}
                    SET version = %s,
                        updated_at = %s
                    WHERE id = %s AND version = %s
                    """,
                    (next_version, now, str(task_id), expected_version),
                )
                if cursor.rowcount != 1:
                    raise ConcurrentTaskUpdateError(str(task_id))

                seq = self._next_event_sequence(cursor, task_id)
                self._insert_event(
                    cursor,
                    task_id=task_id,
                    sequence=seq,
                    event_type="authorization.revoked",
                    actor=trimmed_actor,
                    from_status=current.status,
                    to_status=current.status,
                    payload={
                        "revoked_by": trimmed_actor,
                        "reason": reason.strip(),
                        "policy_reference": policy_reference.strip(),
                        "requirements": list(current.request.authorization_requirements),
                        "task_version": current.version,
                        **(
                            {"authenticated_principal": authenticated_principal.to_audit_payload()}
                            if authenticated_principal is not None else {}
                        ),
                    },
                    occurred_at=now,
                )

        return TaskRecord(
            id=current.id,
            request=current.request,
            status=current.status,
            created_at=current.created_at,
            updated_at=now,
            version=next_version,
            parent_task_id=current.parent_task_id,
            attempt_count=current.attempt_count,
            current_attempt_id=current.current_attempt_id,
        )
