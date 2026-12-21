"""Trusted broker execution context bound to persisted orchestration state."""
from __future__ import annotations

from typing import Any

from core.orchestrator.models import AttemptStatus, TaskStatus


class BrokerExecutionContextError(RuntimeError):
    """Persisted orchestration state cannot establish a trusted execution."""


class BrokerExecutionContext:
    """Immutable identity copied from trusted orchestration state."""

    __slots__ = (
        "execution_id", "task_id", "role", "harness", "requester_id",
        "requester_kind", "project_id", "_sealed",
    )

    def __init__(
        self, *, execution_id: str, task_id: str, role: str, harness: str,
        requester_id: str, requester_kind: str, project_id: str,
    ) -> None:
        values = {
            "execution_id": execution_id, "task_id": task_id, "role": role,
            "harness": harness, "requester_id": requester_id,
            "requester_kind": requester_kind, "project_id": project_id,
        }
        for field, value in values.items():
            limit = 256 if field in {
                "execution_id", "task_id", "requester_id", "project_id"
            } else 128
            if (
                not isinstance(value, str) or not value.strip()
                or len(value) > limit or any(ord(ch) < 32 for ch in value)
            ):
                raise ValueError("Invalid trusted execution context.")
        if requester_kind not in {"human", "agent", "system"}:
            raise ValueError("Invalid trusted requester kind.")
        for field, value in values.items():
            object.__setattr__(self, field, value)
        object.__setattr__(self, "_sealed", True)

    def __setattr__(self, name: str, value: object) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Broker execution context is immutable.")
        object.__setattr__(self, name, value)


class PersistedBrokerExecutionContextFactory:
    """Resolve identity from the authoritative task/attempt repository.

    Callers select only a task and attempt. Execution, project, role, harness,
    and task identity are loaded from persisted state, never caller claims.
    """

    def __init__(
        self, *, repository: Any, requester_id: str,
        requester_kind: str = "system",
    ) -> None:
        if not callable(getattr(repository, "get_task", None)):
            raise TypeError("repository must provide get_task().")
        if not callable(getattr(repository, "get_attempts", None)):
            raise TypeError("repository must provide get_attempts().")
        BrokerExecutionContext(
            execution_id="composition-validation",
            task_id="composition-validation",
            role="composition",
            harness="composition",
            requester_id=requester_id,
            requester_kind=requester_kind,
            project_id="composition-validation",
        )
        self._repository = repository
        self._requester_id = requester_id
        self._requester_kind = requester_kind

    def build(self, *, task_id: str, attempt_id: str) -> BrokerExecutionContext:
        if (
            not isinstance(task_id, str) or not task_id.strip()
            or not isinstance(attempt_id, str) or not attempt_id.strip()
        ):
            raise BrokerExecutionContextError("invalid_execution_selector")

        task = self._repository.get_task(task_id)
        if task is None or str(getattr(task, "id", "")) != task_id:
            raise BrokerExecutionContextError("task_not_found")
        if getattr(task, "status", None) != TaskStatus.EXECUTING:
            raise BrokerExecutionContextError("task_not_executing")
        if str(getattr(task, "current_attempt_id", "")) != attempt_id:
            raise BrokerExecutionContextError("attempt_not_current")

        attempts = self._repository.get_attempts(task_id)
        if not isinstance(attempts, (tuple, list)):
            raise BrokerExecutionContextError("attempt_state_unavailable")
        attempt = next(
            (item for item in attempts if str(getattr(item, "id", "")) == attempt_id),
            None,
        )
        if attempt is None or str(getattr(attempt, "task_id", "")) != task_id:
            raise BrokerExecutionContextError("attempt_not_found")
        if getattr(attempt, "status", None) not in {
            AttemptStatus.QUEUED, AttemptStatus.RUNNING,
        }:
            raise BrokerExecutionContextError("attempt_not_active")

        metadata = getattr(attempt, "metadata", None)
        if not isinstance(metadata, dict) or metadata.get("dispatch_state") != "started":
            raise BrokerExecutionContextError("dispatch_not_confirmed")
        execution_id = metadata.get("harness_execution_id")
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise BrokerExecutionContextError("execution_identity_unavailable")

        project_id = getattr(getattr(task, "request", None), "project_id", None)
        role = getattr(attempt, "role_id", None)
        harness = getattr(attempt, "harness_id", None)
        try:
            return BrokerExecutionContext(
                execution_id=execution_id,
                task_id=task_id,
                role=role,
                harness=harness,
                requester_id=self._requester_id,
                requester_kind=self._requester_kind,
                project_id=project_id,
            )
        except (TypeError, ValueError):
            raise BrokerExecutionContextError(
                "invalid_persisted_execution_identity"
            ) from None
