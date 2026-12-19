"""Explicit task lifecycle transitions and terminal-state rules."""

from __future__ import annotations

from dataclasses import dataclass

from .models import TaskStatus


_TRANSITIONS: dict[TaskStatus, frozenset[TaskStatus]] = {
    TaskStatus.CREATED: frozenset({
        TaskStatus.VALIDATING,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.VALIDATING: frozenset({
        TaskStatus.CONTEXT_RESOLUTION,
        TaskStatus.PLANNING,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.CONTEXT_RESOLUTION: frozenset({
        TaskStatus.PLANNING,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.PLANNING: frozenset({
        TaskStatus.READY,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.READY: frozenset({
        TaskStatus.EXECUTING,
        TaskStatus.WAITING_FOR_APPROVAL,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.EXECUTING: frozenset({
        TaskStatus.WAITING,
        TaskStatus.REVIEW,
        TaskStatus.ESCALATION,
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.WAITING: frozenset({
        TaskStatus.EXECUTING,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.REVIEW: frozenset({
        TaskStatus.EXECUTING,
        TaskStatus.COMPLETED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.ESCALATION: frozenset({
        TaskStatus.EXECUTING,
        TaskStatus.WAITING_FOR_APPROVAL,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    TaskStatus.WAITING_FOR_APPROVAL: frozenset({
        TaskStatus.READY,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    }),
    # A failed task can only be reopened through an explicit retry operation.
    TaskStatus.FAILED: frozenset({
        TaskStatus.READY,
    }),
    TaskStatus.COMPLETED: frozenset(),
    TaskStatus.CANCELLED: frozenset(),
}

_TERMINAL = frozenset({
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
})


@dataclass(frozen=True, slots=True)
class Transition:
    previous: TaskStatus
    current: TaskStatus
    reason: str
    actor: str
    is_terminal: bool


class InvalidTaskTransition(ValueError):
    """Raised when a requested task state transition is not permitted."""


def allowed_transitions(status: TaskStatus) -> frozenset[TaskStatus]:
    return _TRANSITIONS[status]


def is_terminal(status: TaskStatus) -> bool:
    return status in _TERMINAL


def transition_task(
    current: TaskStatus,
    target: TaskStatus,
    *,
    reason: str,
    actor: str = "system",
    explicit_retry: bool = False,
) -> Transition:
    """Validate a transition without mutating persisted task state."""

    if not isinstance(current, TaskStatus) or not isinstance(target, TaskStatus):
        raise TypeError("Both states must be TaskStatus values.")

    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("A non-empty transition reason is required.")

    if not isinstance(actor, str) or not actor.strip():
        raise ValueError("A non-empty transition actor is required.")

    if current == TaskStatus.FAILED and target == TaskStatus.READY:
        if not explicit_retry:
            raise InvalidTaskTransition(
                "Reopening a failed task requires an explicit retry operation."
            )

    if target not in _TRANSITIONS[current]:
        raise InvalidTaskTransition(
            f"Transition '{current.value}' -> '{target.value}' is not permitted."
        )

    return Transition(
        previous=current,
        current=target,
        reason=reason.strip(),
        actor=actor.strip(),
        is_terminal=is_terminal(target),
    )
