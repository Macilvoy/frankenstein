"""Read-only task progress snapshots."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from core.orchestrator.models import (
    AttemptStatus,
    ExecutionAttempt,
    TaskEvent,
    TaskExecutionResult,
    TaskRecord,
    TaskStatus,
)
from core.orchestrator.repositories import PostgresTaskRepository


@dataclass(frozen=True, slots=True)
class TaskProgress:
    task: TaskRecord
    attempts: tuple[ExecutionAttempt, ...]
    recent_events: tuple[TaskEvent, ...]
    event_count: int
    latest_event_sequence: int
    succeeded_attempts: int
    failed_attempts: int
    running_attempts: int
    queued_attempts: int
    last_activity_at: datetime
    results: tuple[TaskExecutionResult, ...] = ()

    @property
    def is_terminal(self) -> bool:
        return self.task.status in {
            TaskStatus.COMPLETED,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }

    @property
    def completion_ratio(self) -> float | None:
        """Return a ratio only when the task has a known attempt count."""
        if not self.attempts:
            return None
        finished = sum(
            attempt.status in {
                AttemptStatus.SUCCEEDED,
                AttemptStatus.FAILED,
                AttemptStatus.INTERRUPTED,
                AttemptStatus.CANCELLED,
            }
            for attempt in self.attempts
        )
        return finished / len(self.attempts)


class TaskProgressReporter:
    """Build task progress from persisted task, attempt and event records."""

    def __init__(self, repository: PostgresTaskRepository) -> None:
        self.repository = repository

    def get_progress(
        self,
        task_id: UUID | str,
        *,
        event_limit: int = 50,
    ) -> TaskProgress:
        if not 1 <= event_limit <= 500:
            raise ValueError("event_limit must be between 1 and 500.")

        task = self.repository.get_task(task_id)
        attempts = self.repository.get_attempts(task_id)
        events = self.repository.list_events(
            task_id,
            after_sequence=0,
            limit=event_limit,
        )
        result_reader = getattr(self.repository, "get_execution_result", None)
        results = tuple(
            result
            for attempt in attempts
            if callable(result_reader)
            for result in (result_reader(task_id, attempt.id),)
            if result is not None
        )

        latest_event = events[-1] if events else None
        latest_activity = task.updated_at
        if latest_event and latest_event.occurred_at > latest_activity:
            latest_activity = latest_event.occurred_at

        return TaskProgress(
            task=task,
            attempts=attempts,
            recent_events=events,
            event_count=len(events),
            latest_event_sequence=(
                latest_event.sequence if latest_event else 0
            ),
            succeeded_attempts=sum(
                item.status == AttemptStatus.SUCCEEDED for item in attempts
            ),
            failed_attempts=sum(
                item.status == AttemptStatus.FAILED for item in attempts
            ),
            running_attempts=sum(
                item.status == AttemptStatus.RUNNING for item in attempts
            ),
            queued_attempts=sum(
                item.status == AttemptStatus.QUEUED for item in attempts
            ),
            last_activity_at=latest_activity,
            results=results,
        )
