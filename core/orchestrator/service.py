"""Application-facing orchestration service boundary.

The service owns task lifecycle decisions and delegates persistence,
planning, worker coordination and cooperative controls to injected
components. It does not execute harnesses.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable, Mapping, Sequence

from .models import AttemptStatus, ExecutionAttempt, TaskRecord, TaskRequest, TaskStatus
if TYPE_CHECKING:
    from core.resources.task_store import TaskResourceStore
from .task_analysis import (
    ApprovedTaskAnalysis,
    TaskAnalysis,
    validate_approved_task_analysis,
)
from core.policies.authorization import (
    ApprovalEvidence,
    AuthorizationContext,
    AuthorizationDecision,
    AuthorizationPolicyEvaluator,
    RejectionEvidence,
)
from .planning import (
    EscalationPolicy,
    ExecutionPlan,
    RetryDecision,
    RetryPolicy,
    RoleDefinition,
    RoutingCandidate,
    RoutingPolicy,
    build_execution_plan,
    evaluate_escalation as evaluate_escalation_policy,
    evaluate_retry,
)


class OrchestrationServiceError(RuntimeError):
    """Raised when an orchestration operation cannot be completed."""


@dataclass(frozen=True, slots=True)
class TaskSubmission:
    task: Any
    plan: ExecutionPlan | None = None


@dataclass(frozen=True, slots=True)
class RetryResult:
    task: Any
    decision: RetryDecision


class OrchestrationService:
    """Coordinates task lifecycle using injected repository and runtime ports.

    Required repository methods:
      create_task(task_record)
      get_task(task_id)
      transition(task_id, target, reason=..., actor=..., explicit_retry=...)
      append_event(task_id, event_type=..., payload=..., actor=...)

    Worker and control services are optional. Their methods are called only
    when the corresponding operation is requested.
    """

    def __init__(
        self,
        *,
        task_repository: Any,
        worker_coordinator: Any | None = None,
        control_service: Any | None = None,
        retry_policy: RetryPolicy | None = None,
        routing_policy: RoutingPolicy | None = None,
        escalation_policy: EscalationPolicy | None = None,
        require_approved_task_analysis: bool = False,
        require_authenticated_approvals: bool = False,
        project_authorization_resolver: Any | None = None,
        task_resource_store: TaskResourceStore | None = None,
    ) -> None:
        if task_repository is None:
            raise ValueError("task_repository is required")
        self._tasks = task_repository
        self._workers = worker_coordinator
        self._controls = control_service
        self._retry_policy = retry_policy or RetryPolicy()
        self._routing_policy = routing_policy or RoutingPolicy()
        self._escalation_policy = escalation_policy or EscalationPolicy()
        if not isinstance(require_approved_task_analysis, bool):
            raise TypeError("require_approved_task_analysis must be a boolean")
        self._require_approved_task_analysis = require_approved_task_analysis
        if not isinstance(require_authenticated_approvals, bool):
            raise TypeError("require_authenticated_approvals must be a boolean")
        repository_enforces_authentication = getattr(
            task_repository, "requires_authenticated_approvals", False
        )
        if require_authenticated_approvals and repository_enforces_authentication is not True:
            raise ValueError(
                "Task repository must independently enforce authenticated approvals"
            )
        self._require_authenticated_approvals = require_authenticated_approvals
        if project_authorization_resolver is not None and not callable(
            getattr(project_authorization_resolver, "authorize_request", None)
        ):
            raise TypeError("project_authorization_resolver must authorize TaskRequest values")
        self._project_authorization = project_authorization_resolver
        if task_resource_store is not None and not callable(
            getattr(task_resource_store, "install", None)
        ):
            raise TypeError("task_resource_store must provide an install method")
        self._task_resource_store = task_resource_store

    @property
    def task_repository(self) -> Any:
        return self._tasks

    def _authorize_task(self, task: Any) -> Any:
        """Enforce trusted project/checkout authorization for a persisted task."""
        if self._project_authorization is not None:
            try:
                self._project_authorization.authorize_request(task.request)
            except Exception as exc:
                raise OrchestrationServiceError(
                    f"Project authorization failed: {type(exc).__name__}"
                ) from exc
        return task

    def _require_project_scope(self, operation: str) -> None:
        if self._project_authorization is None:
            return
        raise OrchestrationServiceError(
            f"{operation} requires an explicit project-scoped task; broad worker operations are disabled"
        )

    def create_task(self, request: TaskRequest) -> Any:
        """Persist a new task only after trusted project context authorization."""
        if not isinstance(request, TaskRequest):
            raise TypeError("request must be a TaskRequest")
        if self._project_authorization is not None:
            try:
                self._project_authorization.authorize_request(request)
            except Exception as exc:
                raise OrchestrationServiceError(
                    f"Project authorization failed: {type(exc).__name__}"
                ) from exc
        try:
            return self._tasks.create_task(
                TaskRecord(request=request)
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task creation failed: {type(exc).__name__}"
            ) from exc

    def create_task_with_resources(
        self,
        request: TaskRequest,
        *,
        resources: Mapping[str, str],
    ) -> Any:
        """Install exact task-pinned content before persisting its task row.

        Filesystem publication and repository persistence cannot share one
        transaction. If installation or persistence fails, any already
        published packages remain task-scoped and are discoverable by the
        read-only retention inventory as unreferenced packages.
        """
        if not isinstance(request, TaskRequest):
            raise TypeError("request must be a TaskRequest")
        if not request.task_resources:
            raise OrchestrationServiceError(
                "Task resource submission requires at least one pinned resource"
            )
        if self._task_resource_store is None:
            raise OrchestrationServiceError(
                "Task resource store is not configured"
            )
        if not isinstance(resources, Mapping):
            raise TypeError("resources must map resource IDs to text content")
        if any(not isinstance(resource_id, str) for resource_id in resources):
            raise TypeError("Task resource mapping keys must be resource ID strings")
        expected_ids = {reference.id for reference in request.task_resources}
        supplied_ids = set(resources)
        if supplied_ids != expected_ids:
            missing = sorted(expected_ids - supplied_ids)
            unexpected = sorted(supplied_ids - expected_ids)
            raise OrchestrationServiceError(
                f"Task resource content does not match request pins "
                f"(missing={missing}, unexpected={unexpected})"
            )
        if any(not isinstance(content, str) for content in resources.values()):
            raise TypeError("Task resource content must be text")

        if self._project_authorization is not None:
            try:
                self._project_authorization.authorize_request(request)
            except Exception as exc:
                raise OrchestrationServiceError(
                    f"Project authorization failed: {type(exc).__name__}"
                ) from exc

        task = TaskRecord(request=request)
        try:
            for reference in request.task_resources:
                self._task_resource_store.install(
                    task.id, reference, resources[reference.id]
                )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task resource installation failed: {type(exc).__name__}; "
                "any already published packages remain visible to retention inventory"
            ) from exc

        try:
            return self._tasks.create_task(task)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task persistence failed after resource installation: "
                f"{type(exc).__name__}; installed packages remain visible to retention inventory"
            ) from exc

    def list_pending_approvals(self, *, limit: int = 100) -> tuple[Any, ...]:
        """Return only approval-waiting tasks through the repository's scope checks."""
        method = getattr(self._tasks, "list_pending_approvals", None)
        if not callable(method):
            raise OrchestrationServiceError("Task repository does not support approval queue inspection.")
        try:
            tasks = method(limit=limit)
            return tuple(self._authorize_task(task) for task in tasks)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Approval queue lookup failed: {type(exc).__name__}"
            ) from exc

    def list_tasks(self, *, limit: int = 100, status=None) -> tuple[Any, ...]:
        """List a bounded task page through the repository's project authorization."""
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        from .models import TaskStatus
        if status is not None and not isinstance(status, TaskStatus):
            raise TypeError("status must be a TaskStatus or None")
        reader = getattr(self._tasks, "list_tasks", None)
        if not callable(reader):
            raise OrchestrationServiceError("Task repository does not support task discovery")
        try:
            return tuple(reader(limit=limit, status=status))
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task listing failed: {type(exc).__name__}"
            ) from exc

    def get_task(self, task_id: str) -> Any:
        try:
            task = self._tasks.get_task(task_id)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task lookup failed: {type(exc).__name__}"
            ) from exc
        if task is None:
            raise OrchestrationServiceError("Task was not found")
        return self._authorize_task(task)

    def list_task_events(
        self,
        task_id: str,
        *,
        after_sequence: int = 0,
        limit: int = 100,
    ) -> tuple[Any, ...]:
        """Return the append-only event history for an authorized task."""
        self.get_task(task_id)
        method = getattr(self._tasks, "list_events", None)
        if not callable(method):
            raise OrchestrationServiceError(
                "Task repository does not support event history"
            )
        try:
            return method(
                task_id, after_sequence=after_sequence, limit=limit,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task event lookup failed: {type(exc).__name__}"
            ) from exc

    def get_task_progress(
        self,
        task_id: str,
        *,
        event_limit: int = 50,
    ):
        """Return persisted progress for a project-authorized task."""
        # Authorize through the application boundary before the reporter reads
        # attempts and events from the repository.
        self.get_task(task_id)
        from .progress import TaskProgressReporter

        try:
            return TaskProgressReporter(self._tasks).get_progress(
                task_id, event_limit=event_limit,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task progress lookup failed: {type(exc).__name__}"
            ) from exc

    def list_task_artifacts(self, task_id: str, attempt_id: str):
        """List artifact metadata only after task-scope authorization."""
        self.get_task(task_id)
        reader = getattr(self._tasks, "list_execution_artifacts", None)
        if not callable(reader):
            raise OrchestrationServiceError(
                "Task repository does not support execution artifacts."
            )
        try:
            return tuple(reader(task_id, attempt_id))
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task artifact listing failed: {type(exc).__name__}"
            ) from exc

    def get_task_artifact(self, task_id: str, attempt_id: str, artifact_id: str):
        """Read one artifact only after task-scope authorization."""
        self.get_task(task_id)
        reader = getattr(self._tasks, "get_execution_artifact", None)
        if not callable(reader):
            raise OrchestrationServiceError(
                "Task repository does not support execution artifacts."
            )
        try:
            return reader(task_id, attempt_id, artifact_id)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task artifact retrieval failed: {type(exc).__name__}"
            ) from exc

    def get_task_results(self, task_id: str):
        """Return separately persisted results after task-scope authorization."""
        self.get_task(task_id)
        reader = getattr(self._tasks, "get_execution_result", None)
        if not callable(reader):
            raise OrchestrationServiceError(
                "Task repository does not support persisted execution results."
            )
        try:
            return tuple(
                result
                for attempt in self._tasks.get_attempts(task_id)
                for result in (reader(task_id, attempt.id),)
                if result is not None
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task result lookup failed: {type(exc).__name__}"
            ) from exc

    def transition_task(
        self,
        task_id: str,
        target: TaskStatus,
        *,
        expected_version: int,
        reason: str,
        actor: str = "orchestrator",
        explicit_retry: bool = False,
    ) -> Any:
        """Apply one state-machine transition through the authorized repository."""
        if not isinstance(target, TaskStatus):
            raise TypeError("target must be a TaskStatus")
        task = self.get_task(task_id)
        if task.version != expected_version:
            raise OrchestrationServiceError(
                f"Task version changed: expected {expected_version}, found {task.version}"
            )
        transition = getattr(self._tasks, "transition", None)
        if not callable(transition):
            raise OrchestrationServiceError(
                "Task repository does not support lifecycle transitions"
            )
        try:
            transition(
                task_id,
                expected_version=expected_version,
                target=target,
                reason=reason,
                actor=actor,
                explicit_retry=explicit_retry,
            )
            return self.get_task(task_id)
        except OrchestrationServiceError:
            raise
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task transition failed: {type(exc).__name__}"
            ) from exc

    def plan_task(
        self,
        *,
        roles: Sequence[RoleDefinition],
        candidates: Sequence[RoutingCandidate],
        required_capabilities: Sequence[str] = (),
        task_type: str | None = None,
        required_context_tokens: int = 0,
        task_id: str | None = None,
    ) -> ExecutionPlan:
        """Build a deterministic plan; caller supplies discovered capabilities."""
        if task_id is not None:
            task = self.get_task(task_id)
            if task.status not in (TaskStatus.PLANNING, TaskStatus.READY):
                raise OrchestrationServiceError(
                    f"Cannot plan a task in state {task.status}"
                )

        plan = build_execution_plan(
            roles=roles,
            candidates=candidates,
            required_capabilities=required_capabilities,
            task_type=task_type,
            routing_policy=self._routing_policy,
            escalation_policy=self._escalation_policy,
            required_context_tokens=required_context_tokens,
        )

        if task_id is not None:
            self._append_event(
                task_id,
                "orchestration.plan_created",
                {
                    "plan_version": plan.plan_version,
                    "role_id": plan.role.role_id if plan.role else None,
                    "harness_id": (
                        plan.route.selected.harness_id
                        if plan.route.selected else None
                    ),
                    "model_id": (
                        plan.route.selected.model_id
                        if plan.route.selected else None
                    ),
                    "escalation_required": plan.escalation.required,
                    "escalation_reason": plan.escalation.reason,
                },
            )
        return plan

    def prepare_execution(
        self,
        task_id: str,
        plan: ExecutionPlan,
        *,
        expected_version: int,
        actor: str = "orchestrator",
        approved_analysis: ApprovedTaskAnalysis | None = None,
        task_analysis: TaskAnalysis | None = None,
    ) -> TaskSubmission:
        """Persist the selected plan as a queued attempt and atomically READY it.

        The repository owns the transaction that binds attempt creation to the
        PLANNING -> READY transition. No worker dispatch occurs in this method.
        """
        task = self.get_task(task_id)
        if task.status != TaskStatus.PLANNING:
            raise OrchestrationServiceError(
                f"Cannot prepare execution for a task in state {task.status}"
            )
        if task.version != expected_version:
            raise OrchestrationServiceError(
                f"Task version changed: expected {expected_version}, found {task.version}"
            )
        if not isinstance(plan, ExecutionPlan):
            raise TypeError("plan must be an ExecutionPlan")
        selected = plan.route.selected
        if selected is None or plan.role is None:
            raise OrchestrationServiceError(
                "Execution plan must contain both an eligible role and route"
            )
        if plan.escalation.required:
            raise OrchestrationServiceError(
                "An escalation-required plan cannot be dispatched as a normal attempt"
            )

        required_analysis_fingerprint = None
        if self._require_approved_task_analysis:
            if approved_analysis is None:
                raise OrchestrationServiceError(
                    "Execution requires an explicitly approved task analysis"
                )
            if task_analysis is None:
                raise OrchestrationServiceError(
                    "The reviewed task analysis must accompany its approval"
                )
            validate_approved_task_analysis(
                task.request, task_analysis, approved_analysis,
            )
            if (
                plan.approved_analysis_fingerprint != approved_analysis.analysis_fingerprint
                or plan.approved_request_fingerprint != approved_analysis.request_fingerprint
            ):
                raise OrchestrationServiceError(
                    "Execution plan was not built from this approved task analysis"
                )
            required_analysis_fingerprint = approved_analysis.analysis_fingerprint
        elif approved_analysis is not None:
            if task_analysis is None:
                raise OrchestrationServiceError(
                    "The reviewed task analysis must accompany its approval"
                )
            validate_approved_task_analysis(
                task.request, task_analysis, approved_analysis,
            )
            if (
                plan.approved_analysis_fingerprint != approved_analysis.analysis_fingerprint
                or plan.approved_request_fingerprint != approved_analysis.request_fingerprint
            ):
                raise OrchestrationServiceError(
                    "Execution plan was not built from this approved task analysis"
                )
            required_analysis_fingerprint = approved_analysis.analysis_fingerprint

        attempt = ExecutionAttempt(
            task_id=str(task.id),
            status=AttemptStatus.QUEUED,
            role_id=plan.role.role_id,
            harness_id=selected.harness_id,
            model_id=selected.model_id,
            metadata={
                "plan_version": plan.plan_version,
                "route_score": plan.route.score,
                "route_rationale": plan.route.rationale,
                "role_rationale": plan.role.rationale,
                "prepared_at": plan.created_at.isoformat(),
                "context_window": selected.max_context_tokens,
                "max_context_tokens": selected.max_context_tokens,
                "max_output_tokens": selected.max_output_tokens,
                "model_metadata": dict(selected.metadata),
            },
        )
        prepare = getattr(self._tasks, "prepare_execution", None)
        if not callable(prepare):
            raise OrchestrationServiceError(
                "Task repository does not support atomic execution preparation"
            )
        try:
            if required_analysis_fingerprint is None:
                prepare(
                    attempt, expected_version=expected_version, actor=actor,
                )
            else:
                prepare(
                    attempt,
                    expected_version=expected_version,
                    actor=actor,
                    required_analysis_fingerprint=required_analysis_fingerprint,
                    required_request_fingerprint=approved_analysis.request_fingerprint,
                )
            updated = self.get_task(task_id)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Execution preparation failed: {type(exc).__name__}"
            ) from exc
        return TaskSubmission(task=updated, plan=plan)

    def claim_next_task(
        self,
        *,
        worker_id: str,
        lease_seconds: int = 60,
    ) -> Any | None:
        """Claim one READY task; the worker remains responsible for execution."""
        if self._workers is None:
            raise OrchestrationServiceError(
                "Worker coordination is not configured"
            )
        if self._project_authorization is not None:
            self._require_project_scope("Unscoped worker claim")
        try:
            return self._workers.claim_ready_task(
                worker_id, lease_seconds=lease_seconds
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task claim failed: {type(exc).__name__}"
            ) from exc

    def find_recoverable_task(self, task_id: str | None = None) -> Any | None:
        """Read a recoverable native execution candidate without claiming it."""
        if self._workers is None:
            raise OrchestrationServiceError("Worker coordination is not configured")
        if self._project_authorization is not None:
            if task_id is None:
                self._require_project_scope("Unscoped recovery lookup")
            self.get_task(task_id)
        try:
            return self._workers.peek_recoverable_task(task_id=task_id)
        except Exception as exc:
            raise OrchestrationServiceError(f"Execution recovery lookup failed: {type(exc).__name__}") from exc

    def claim_recoverable_task(
        self,
        *,
        worker_id: str,
        lease_seconds: int = 60,
        task_id: str | None = None,
        expected_attempt_id: str | None = None,
        expected_task_version: int | None = None,
        expected_requirements: tuple[str, ...] | None = None,
        policy_context_fingerprint: str | None = None,
        authorization_decision: Any | None = None,
    ) -> Any | None:
        """Claim an existing native execution after authorization verification."""
        if self._workers is None:
            raise OrchestrationServiceError(
                "Worker coordination is not configured"
            )
        if self._project_authorization is not None:
            if task_id is None:
                self._require_project_scope("Unscoped recovery claim")
            self.get_task(task_id)
        try:
            return self._workers.claim_recoverable_task(
                worker_id,
                lease_seconds=lease_seconds,
                task_id=task_id,
                expected_attempt_id=expected_attempt_id,
                expected_task_version=expected_task_version,
                expected_requirements=expected_requirements,
                policy_context_fingerprint=policy_context_fingerprint,
                authorization_decision=authorization_decision,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Execution recovery claim failed: {type(exc).__name__}"
            ) from exc

    def heartbeat(self, lease: Any, *, lease_seconds: int = 60) -> Any:
        if self._workers is None:
            raise OrchestrationServiceError(
                "Worker coordination is not configured"
            )
        if self._project_authorization is not None:
            self.get_task(str(lease.task_id))
        try:
            return self._workers.heartbeat(
                lease, lease_seconds=lease_seconds
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Worker heartbeat failed: {type(exc).__name__}"
            ) from exc

    def request_pause(
        self, task_id: str, *, requested_by: str = "user"
    ) -> Any:
        return self._request_control(task_id, "pause", requested_by)

    def request_cancel(
        self, task_id: str, *, requested_by: str = "user"
    ) -> Any:
        return self._request_control(task_id, "cancel", requested_by)

    def _request_control(
        self, task_id: str, action: str, requested_by: str
    ) -> Any:
        if self._controls is None:
            raise OrchestrationServiceError(
                "Task control service is not configured"
            )
        if self._project_authorization is not None:
            self.get_task(task_id)
        try:
            return self._controls.request(
                task_id, action, requested_by=requested_by
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task {action} request failed: {type(exc).__name__}"
            ) from exc

    def get_pending_worker_control(self, lease: Any) -> Any:
        """Read a pending control request owned by this worker lease."""
        if self._controls is None:
            raise OrchestrationServiceError(
                "Task control service is not configured"
            )
        try:
            return self._controls.get_pending_control(lease)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Pending worker control lookup failed: {type(exc).__name__}"
            ) from exc

    def apply_worker_control(self, lease: Any) -> Any:
        if self._controls is None:
            raise OrchestrationServiceError(
                "Task control service is not configured"
            )
        try:
            return self._controls.apply_worker_control(lease)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Worker control acknowledgement failed: {type(exc).__name__}"
            ) from exc

    def resume_task(
        self, task_id: str, *, resumed_by: str = "user"
    ) -> Any:
        if self._controls is None:
            raise OrchestrationServiceError(
                "Task control service is not configured"
            )
        if self._project_authorization is not None:
            self.get_task(task_id)
        try:
            return self._controls.resume(task_id, resumed_by=resumed_by)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task resume failed: {type(exc).__name__}"
            ) from exc

    def retry_task(
        self,
        task_id: str,
        *,
        failure_category: str | None,
        attempt_number: int,
        explicit_retry: bool = False,
        actor: str = "user",
    ) -> RetryResult:
        """Schedule a retry using the persisted attempt as the source of truth."""
        task = self.get_task(task_id)
        if task.status != TaskStatus.FAILED:
            raise OrchestrationServiceError("Only failed tasks can be retried")

        if task.current_attempt_id is None or task.attempt_count < 1:
            raise OrchestrationServiceError(
                "Failed task has no persisted current execution attempt"
            )

        try:
            attempts = self._tasks.get_attempts(task_id)
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Could not verify persisted attempt history: {type(exc).__name__}"
            ) from exc

        current_attempt = next(
            (
                item for item in attempts
                if str(item.id) == str(task.current_attempt_id)
            ),
            None,
        )
        if current_attempt is None or current_attempt.status.value != "failed":
            raise OrchestrationServiceError(
                "Retry requires the persisted current attempt to be FAILED"
            )

        # Do not let a caller understate the persisted attempt count.
        if isinstance(attempt_number, bool) or attempt_number != task.attempt_count:
            raise OrchestrationServiceError(
                "Supplied attempt number does not match persisted task history"
            )

        persisted_category = current_attempt.failure_category
        decision = evaluate_retry(
            self._retry_policy,
            attempt_number=task.attempt_count,
            failure_category=persisted_category,
            explicit_retry=explicit_retry,
        )
        if not decision.allowed:
            return RetryResult(task, decision)

        schedule = getattr(self._tasks, "schedule_retry", None)
        if not callable(schedule):
            raise OrchestrationServiceError(
                "Task repository does not support atomic retry scheduling"
            )
        if decision.next_retry_at is None:
            raise OrchestrationServiceError(
                "Allowed retry decision has no scheduled timestamp"
            )

        try:
            updated = schedule(
                task_id,
                expected_version=task.version,
                available_at=decision.next_retry_at,
                reason=f"retry approved: {decision.reason}",
                actor=actor,
                payload={
                    "next_attempt_number": decision.attempt_number,
                    "delay_seconds": decision.delay_seconds,
                    "next_retry_at": decision.next_retry_at.isoformat(),
                    "failure_category": persisted_category,
                },
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Atomic retry scheduling failed: {type(exc).__name__}"
            ) from exc

        return RetryResult(updated, decision)

    def evaluate_escalation(
        self,
        *,
        route: Any = None,
        retry: RetryDecision | None = None,
        failure_category: str | None = None,
        quality_score: float | None = None,
        task_id: str | None = None,
        actor: str = "system",
    ) -> Any:
        """Evaluate escalation and optionally persist its decision.

        Persistence records a recommendation only. It does not change task
        state, authorize cloud execution, or initiate a harness handoff.
        """
        decision = evaluate_escalation_policy(
            self._escalation_policy,
            route=route,
            retry=retry,
            failure_category=failure_category,
            quality_score=quality_score,
        )

        # Preserve the original policy-only behavior for existing callers.
        if task_id is None:
            return decision

        if not isinstance(task_id, str) or not task_id.strip():
            raise ValueError("A valid task_id is required for persistence.")
        if (
            not isinstance(actor, str)
            or not actor.strip()
            or len(actor) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in actor)
        ):
            raise ValueError("Invalid escalation event actor.")

        if failure_category is not None and (
            not isinstance(failure_category, str)
            or len(failure_category) > 128
        ):
            raise ValueError("Invalid escalation failure category.")

        if quality_score is not None:
            if (
                isinstance(quality_score, bool)
                or not isinstance(quality_score, (int, float))
                or quality_score != quality_score
                or quality_score < 0
                or quality_score > 1
            ):
                raise ValueError("Persisted quality scores must be between 0 and 1.")

        append_event = getattr(self._tasks, "append_event", None)
        if not callable(append_event):
            raise OrchestrationServiceError(
                "Task repository does not support durable event recording."
            )

        route_available = (
            None if route is None
            else getattr(route, "selected", None) is not None
        )

        retry_evidence = None
        if retry is not None:
            retry_evidence = {
                "allowed": bool(retry.allowed),
                "reason": retry.reason,
                "attempt_number": getattr(retry, "attempt_number", None),
            }

        payload = {
            "required": decision.required,
            "reason": decision.reason,
            "prefer_cloud": decision.prefer_cloud,
            "recommended_action": decision.recommended_action,
            "failure_category": failure_category,
            "route_available": route_available,
            "retry_decision": retry_evidence,
            "quality_score": quality_score,
            "action_taken": "none",
            "cloud_handoff_started": False,
            "task_state_changed": False,
        }

        try:
            append_event(
                task_id,
                event_type="orchestration.escalation_decision",
                payload=payload,
                actor=actor,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Could not persist escalation decision: {type(exc).__name__}"
            ) from exc

        return decision

    def _append_event(
        self,
        task_id: str,
        event_type: str,
        payload: dict[str, Any],
        *,
        actor: str = "orchestrator",
    ) -> Any:
        append = getattr(self._tasks, "append_event", None)
        if not callable(append):
            raise OrchestrationServiceError(
                "Task repository does not support append_event"
            )
        try:
            return append(
                task_id,
                event_type=event_type,
                payload=payload,
                actor=actor,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Could not persist orchestration event: {type(exc).__name__}"
            ) from exc

    def fail_pre_dispatch_execution(
        self,
        lease,
        attempt_id: str,
        *,
        failure_type: str,
        actor: str = "worker",
    ):
        """Atomically finalize a failure proven to precede native dispatch."""
        if self._workers is None:
            raise OrchestrationServiceError(
                "Worker coordination is not configured"
            )
        try:
            return self._workers.fail_pre_dispatch_execution(
                lease,
                attempt_id,
                failure_type=failure_type,
                actor=actor,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Pre-dispatch finalization failed: {type(exc).__name__}"
            ) from exc

    def finalize_execution(
        self,
        lease,
        attempt_id: str,
        *,
        actor: str = "worker",
    ):
        """Finalize a terminal harness attempt through worker coordination."""
        if self._workers is None:
            raise OrchestrationServiceError(
                "Worker coordination is not configured"
            )
        try:
            return self._workers.finalize_execution(
                lease, attempt_id, actor=actor
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Execution finalization failed: {type(exc).__name__}"
            ) from exc

    def find_ready_task(self) -> TaskRecord | None:
        """Identify a READY task without acquiring a lease."""
        if self._workers is None:
            raise OrchestrationServiceError(
                "Worker coordination is not configured"
            )
        if self._project_authorization is not None:
            self._require_project_scope("Unscoped ready-task lookup")
        try:
            return self._workers.peek_ready_task()
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Ready task lookup failed: {type(exc).__name__}"
            ) from exc

    def claim_authorized_task(
        self,
        *,
        worker_id: str,
        task_id: str,
        expected_version: int,
        expected_requirements: tuple[str, ...],
        decision: AuthorizationDecision,
        evaluator: AuthorizationPolicyEvaluator,
        auth_context_builder: Callable[[TaskRecord, Any], AuthorizationContext],
        lease_seconds: int = 60,
    ) -> Any | None:
        """Atomically revalidate and claim an authorized READY task."""
        if self._workers is None:
            raise OrchestrationServiceError(
                "Worker coordination is not configured"
            )
        if self._project_authorization is not None:
            self.get_task(task_id)
        try:
            return self._workers.claim_authorized_task(
                worker_id,
                task_id=task_id,
                expected_version=expected_version,
                expected_requirements=expected_requirements,
                decision=decision,
                evaluator=evaluator,
                auth_context_builder=auth_context_builder,
                lease_seconds=lease_seconds,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Authorized task claim failed: {type(exc).__name__}"
            ) from exc

    def record_task_analysis(
        self,
        task_id: str,
        analysis: TaskAnalysis,
        *,
        expected_version: int,
        actor: str | None = None,
    ) -> Any:
        """Persist an advisory proposal; this does not approve or authorize it."""
        task = self.get_task(task_id)
        if task.version != expected_version:
            raise OrchestrationServiceError(
                f"Task version changed: expected {expected_version}, found {task.version}"
            )
        method = getattr(self._tasks, "record_task_analysis", None)
        if not callable(method):
            raise OrchestrationServiceError(
                "Task repository does not support durable task-analysis proposals"
            )
        try:
            return method(
                task_id, analysis, expected_version=expected_version,
                actor=actor or analysis.analyzer_id,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task-analysis persistence failed: {type(exc).__name__}"
            ) from exc

    def approve_task_analysis(
        self,
        task_id: str,
        analysis: TaskAnalysis,
        approval: ApprovedTaskAnalysis,
        *,
        expected_version: int,
    ) -> Any:
        """Persist human planning approval without changing task state or execution authorization."""
        task = self.get_task(task_id)
        if task.version != expected_version:
            raise OrchestrationServiceError(
                f"Task version changed: expected {expected_version}, found {task.version}"
            )
        validate_approved_task_analysis(task.request, analysis, approval)
        method = getattr(self._tasks, "approve_task_analysis", None)
        if not callable(method):
            raise OrchestrationServiceError(
                "Task repository does not support durable task-analysis approval"
            )
        try:
            return method(
                task_id, analysis, approval, expected_version=expected_version,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task-analysis approval persistence failed: {type(exc).__name__}"
            ) from exc

    def record_approval_required(
        self,
        task_id: str,
        *,
        expected_version: int,
        decision: AuthorizationDecision,
        actor: str = "orchestrator",
    ) -> TaskRecord:
        """Atomically move a READY task to WAITING_FOR_APPROVAL."""
        if self._project_authorization is not None:
            self.get_task(task_id)
        method = getattr(self._tasks, "record_approval_required", None)
        if not callable(method):
            raise OrchestrationServiceError(
                "Task repository does not support record_approval_required"
            )
        try:
            return method(
                task_id,
                expected_version=expected_version,
                decision=decision,
                actor=actor,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Recording approval requirement failed: {type(exc).__name__}"
            ) from exc

    def record_authorization_failure(
        self,
        task_id: str,
        *,
        expected_version: int,
        decision: AuthorizationDecision,
        actor: str = "orchestrator",
    ) -> TaskRecord:
        """Atomically fail a READY task on denied or unknown authorization."""
        if self._project_authorization is not None:
            self.get_task(task_id)
        method = getattr(self._tasks, "record_authorization_failure", None)
        if not callable(method):
            raise OrchestrationServiceError(
                "Task repository does not support record_authorization_failure"
            )
        try:
            return method(
                task_id,
                expected_version=expected_version,
                decision=decision,
                actor=actor,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Recording authorization failure failed: {type(exc).__name__}"
            ) from exc

    def approve_task(
        self,
        task_id: str,
        *,
        expected_version: int,
        approver_id: str,
        requirements_covered: Sequence[str],
        policy_reference: str,
        policy_context_fingerprint: str,
        reason: str = "",
        expected_policy_context_fingerprint: str | None = None,
        decided_at: datetime | None = None,
    ) -> TaskRecord:
        """Atomically approve a WAITING_FOR_APPROVAL task -> READY."""
        if self._project_authorization is not None:
            self.get_task(task_id)
        method = getattr(self._tasks, "approve_task", None)
        if not callable(method):
            raise OrchestrationServiceError(
                "Task repository does not support approve_task"
            )
        evidence = ApprovalEvidence(
            approver_id=approver_id,
            decided_at=decided_at or datetime.now(timezone.utc),
            requirements_covered=tuple(requirements_covered),
            policy_reference=policy_reference,
            policy_context_fingerprint=policy_context_fingerprint,
            reason=reason,
        )
        try:
            return method(
                task_id,
                expected_version=expected_version,
                evidence=evidence,
                expected_policy_context_fingerprint=expected_policy_context_fingerprint,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task approval failed: {type(exc).__name__}"
            ) from exc

    def reject_task(
        self,
        task_id: str,
        *,
        expected_version: int,
        approver_id: str,
        requirements_rejected: Sequence[str],
        policy_reference: str,
        policy_context_fingerprint: str,
        reason: str = "",
        target_status: TaskStatus = TaskStatus.CANCELLED,
        decided_at: datetime | None = None,
    ) -> TaskRecord:
        """Atomically reject a WAITING_FOR_APPROVAL task."""
        if self._project_authorization is not None:
            self.get_task(task_id)
        method = getattr(self._tasks, "reject_task", None)
        if not callable(method):
            raise OrchestrationServiceError(
                "Task repository does not support reject_task"
            )
        evidence = RejectionEvidence(
            approver_id=approver_id,
            decided_at=decided_at or datetime.now(timezone.utc),
            requirements_rejected=tuple(requirements_rejected),
            policy_reference=policy_reference,
            policy_context_fingerprint=policy_context_fingerprint,
            reason=reason,
        )
        try:
            return method(
                task_id,
                expected_version=expected_version,
                evidence=evidence,
                target_status=target_status,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Task rejection failed: {type(exc).__name__}"
            ) from exc

    def revoke_authorization(
        self,
        task_id: str,
        *,
        expected_version: int,
        actor: str,
        reason: str,
        policy_reference: str = "manual-revocation",
    ) -> TaskRecord:
        """Atomically revoke authorization for a task."""
        if self._project_authorization is not None:
            self.get_task(task_id)
        method = getattr(self._tasks, "revoke_authorization", None)
        if not callable(method):
            raise OrchestrationServiceError(
                "Task repository does not support revoke_authorization"
            )
        try:
            return method(
                task_id,
                expected_version=expected_version,
                actor=actor,
                reason=reason,
                policy_reference=policy_reference,
            )
        except Exception as exc:
            raise OrchestrationServiceError(
                f"Authorization revocation failed: {type(exc).__name__}"
            ) from exc

