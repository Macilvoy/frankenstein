"""Core task and execution contracts for Frankenstein orchestration."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from uuid import uuid4


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class TaskStatus(StrEnum):
    CREATED = "created"
    VALIDATING = "validating"
    CONTEXT_RESOLUTION = "context_resolution"
    PLANNING = "planning"
    READY = "ready"
    EXECUTING = "executing"
    WAITING = "waiting"
    REVIEW = "review"
    ESCALATION = "escalation"
    WAITING_FOR_APPROVAL = "waiting_for_approval"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class AttemptStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    INTERRUPTED = "interrupted"
    CANCELLED = "cancelled"


@dataclass(frozen=True, slots=True)
class TaskResourceReference:
    """Immutable package identity staged in one task's private resource store."""

    id: str
    type: str
    version: str
    checksum: str

    def __post_init__(self) -> None:
        import re
        safe = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
        if not isinstance(self.id, str) or not safe.fullmatch(self.id):
            raise ValueError("Task resource ID is not a safe identifier.")
        if not isinstance(self.version, str) or not safe.fullmatch(self.version):
            raise ValueError("Task resource version is not a safe identifier.")
        if self.type not in {"instruction", "workflow", "skill", "project-profile", "template", "integration-config", "role-config"}:
            raise ValueError("Unsupported task resource type.")
        if not isinstance(self.checksum, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", self.checksum):
            raise ValueError("Task resource checksum must be a SHA-256 hex digest.")

@dataclass(frozen=True, slots=True)
class TaskRequest:
    """User intent and scope captured when creating a task.

    Never put raw credentials, access tokens, or secret values in these
    fields. Use opaque credential references and authorization metadata.
    """

    request: str
    intended_outcome: str = ""
    explicit_requirements: tuple[str, ...] = ()
    acceptance_criteria: tuple[str, ...] = ()
    project_id: str | None = None
    checkout_id: str | None = None
    user_constraints: tuple[str, ...] = ()
    authorization_requirements: tuple[str, ...] = ()
    task_resources: tuple[TaskResourceReference, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.task_resources, tuple) or any(not isinstance(item, TaskResourceReference) for item in self.task_resources):
            raise TypeError("task_resources must contain TaskResourceReference values.")
        resource_ids = [item.id for item in self.task_resources]
        if len(resource_ids) != len(set(resource_ids)):
            raise ValueError("Task resource IDs must be unique.")
        if not isinstance(self.request, str) or not self.request.strip():
            raise ValueError("Task request must be a non-empty string.")
        if len(self.request) > 200_000:
            raise ValueError("Task request exceeds the 200,000-character limit.")

        for name in (
            "intended_outcome",
            "explicit_requirements",
            "acceptance_criteria",
            "user_constraints",
            "authorization_requirements",
            "project_id",
            "checkout_id",
        ):
            value = getattr(self, name)
            if isinstance(value, str) and len(value) > 200_000:
                raise ValueError(f"{name} exceeds the allowed length.")
            if isinstance(value, tuple):
                if any(not isinstance(item, str) or not item.strip() for item in value):
                    raise ValueError(f"{name} must contain non-empty strings.")


@dataclass(frozen=True, slots=True)
class TaskRecord:
    """Authoritative task snapshot; persistence is provided separately."""

    request: TaskRequest
    id: str = field(default_factory=lambda: str(uuid4()))
    status: TaskStatus = TaskStatus.CREATED
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    version: int = 0
    parent_task_id: str | None = None
    attempt_count: int = 0
    current_attempt_id: str | None = None

    def __post_init__(self) -> None:
        if not self.id or not isinstance(self.id, str):
            raise ValueError("Task ID must be a non-empty string.")
        if self.version < 0:
            raise ValueError("Task version cannot be negative.")
        if self.attempt_count < 0:
            raise ValueError("Attempt count cannot be negative.")
        if self.updated_at < self.created_at:
            raise ValueError("Task update time cannot precede creation time.")


@dataclass(frozen=True, slots=True)
class ExecutionAttempt:
    """One execution attempt; retries create new records, not overwritten ones."""

    task_id: str
    id: str = field(default_factory=lambda: str(uuid4()))
    status: AttemptStatus = AttemptStatus.QUEUED
    role_id: str | None = None
    harness_id: str | None = None
    model_id: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    failure_category: str | None = None
    metadata: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.task_id:
            raise ValueError("Attempt must reference a task.")
        if self.finished_at and not self.started_at:
            raise ValueError("A finished attempt must have a start time.")
        if self.started_at and self.finished_at and self.finished_at < self.started_at:
            raise ValueError("Attempt finish time cannot precede start time.")


@dataclass(frozen=True, slots=True)
class TaskExecutionResult:
    """Credential-redacted, bounded output captured for one terminal attempt."""

    task_id: str
    attempt_id: str
    status: AttemptStatus
    output: str
    created_at: datetime = field(default_factory=utc_now)

    def __post_init__(self) -> None:
        if not self.task_id or not self.attempt_id:
            raise ValueError("Execution result must reference a task and attempt.")
        if not isinstance(self.status, AttemptStatus):
            raise TypeError("Execution result status must be an AttemptStatus.")
        if not isinstance(self.output, str):
            raise TypeError("Execution result output must be text.")
        if len(self.output) > 1_000_000:
            raise ValueError("Execution result output exceeds the storage limit.")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("Execution result timestamp must be timezone-aware.")


@dataclass(frozen=True, slots=True)
class TaskEvent:
    """Append-only lifecycle event with a per-task sequence number."""

    task_id: str
    sequence: int
    event_type: str
    occurred_at: datetime = field(default_factory=utc_now)
    id: str = field(default_factory=lambda: str(uuid4()))
    from_status: TaskStatus | None = None
    to_status: TaskStatus | None = None
    actor: str = "system"
    payload: dict[str, object] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.task_id:
            raise ValueError("Event must reference a task.")
        if self.sequence < 1:
            raise ValueError("Event sequence must be positive.")
        if not self.event_type.strip():
            raise ValueError("Event type must not be empty.")
        if not self.actor.strip():
            raise ValueError("Event actor must not be empty.")
