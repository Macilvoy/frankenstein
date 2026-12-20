"""Frankenstein task orchestration domain contracts."""

from .models import (
    AttemptStatus,
    ExecutionAttempt,
    TaskEvent,
    TaskRecord,
    TaskRequest,
    TaskStatus,
)
from .state_machine import (
    InvalidTaskTransition,
    Transition,
    allowed_transitions,
    is_terminal,
    transition_task,
)

__all__ = [
    "AttemptStatus",
    "ExecutionAttempt",
    "InvalidTaskTransition",
    "TaskEvent",
    "TaskRecord",
    "TaskRequest",
    "TaskStatus",
    "Transition",
    "allowed_transitions",
    "is_terminal",
    "transition_task",
    "PostgresCredentialConnectionFactory",
    "PostgresConnectionError",
]
from core.orchestrator.repositories import PostgresTaskRepository, RepositoryError, TaskNotFoundError, ConcurrentTaskUpdateError, DuplicateTaskError
from core.orchestrator.progress import TaskProgress, TaskProgressReporter
from core.orchestrator.workers import WorkerCoordinator, WorkerLease, WorkerCoordinationError, LeaseLostError
from core.orchestrator.controls import TaskControlService, TaskControlError, PendingTaskControl

from .planning import (
    EscalationDecision, EscalationPolicy, ExecutionPlan,
    RetryDecision, RetryPolicy, RoleAssignment, RoleDefinition,
    RouteDecision, RoutingCandidate, RoutingPolicy,
    assign_role, build_execution_plan, evaluate_escalation,
    evaluate_retry, select_route,
)

from .preparation import (
    TaskAnalysisResult,
    TaskApprovalResult,
    TaskPreparationCoordinator,
)

from .service import (
    OrchestrationService, OrchestrationServiceError,
    RetryResult, TaskSubmission,
)


from .postgres import (
    PostgresConnectionError,
    PostgresCredentialConnectionFactory,
)
