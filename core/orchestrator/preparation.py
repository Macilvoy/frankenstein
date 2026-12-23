"""Coordinated, non-dispatching task preparation workflow.

This coordinator composes the existing task lifecycle, advisory analysis,
human approval, verified capability discovery, routing and atomic preparation
boundaries. It never starts a harness.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Sequence

from core.orchestrator.capability_planning import (
    build_approved_discovered_execution_plan,
)
from core.orchestrator.models import TaskStatus
from core.orchestrator.planning import RoleDefinition, RoutingCandidate
from core.orchestrator.service import OrchestrationService, TaskSubmission
from core.orchestrator.task_analysis import (
    ApprovedTaskAnalysis,
    TaskAnalysis,
    TaskAnalyzer,
    analyze_task_request,
    approve_task_analysis,
    validate_approved_task_analysis,
)


@dataclass(frozen=True, slots=True)
class TaskAnalysisResult:
    """Validated advisory analysis and the task snapshot after PLANNING begins."""

    task: Any
    analysis: TaskAnalysis


@dataclass(frozen=True, slots=True)
class TaskApprovalResult:
    """Explicit planning approval and the updated durable task snapshot."""

    task: Any
    approval: ApprovedTaskAnalysis


class TaskPreparationCoordinator:
    """Run analysis, approval and verified planning as explicit separate steps."""

    def __init__(
        self,
        *,
        orchestration: OrchestrationService,
        analyzer: TaskAnalyzer,
        capability_catalog: Any,
        routing_profiles: Sequence[RoutingCandidate],
        roles: Sequence[RoleDefinition],
        required_context_tokens: int = 0,
        project_context_builder: Callable[[Any], Any] | None = None,
        project_resource_compatibility_validator: Callable[[Any, str], None] | None = None,
    ) -> None:
        if orchestration is None:
            raise ValueError("orchestration is required")
        if not callable(getattr(analyzer, "analyze", None)):
            raise TypeError("analyzer must implement analyze(request)")
        discover = getattr(capability_catalog, "discover", None)
        if not callable(discover):
            discover = getattr(capability_catalog, "discover_capabilities", None)
        if not callable(discover):
            raise TypeError(
                "capability_catalog must implement discover() or "
                "discover_capabilities()"
            )
        if not isinstance(routing_profiles, (tuple, list)) or any(
            not isinstance(item, RoutingCandidate) for item in routing_profiles
        ):
            raise TypeError("routing_profiles must contain RoutingCandidate values")
        if not isinstance(roles, (tuple, list)) or any(
            not isinstance(item, RoleDefinition) for item in roles
        ):
            raise TypeError("roles must contain RoleDefinition values")
        if (
            isinstance(required_context_tokens, bool)
            or not isinstance(required_context_tokens, int)
            or required_context_tokens < 0
        ):
            raise ValueError("required_context_tokens must be a non-negative integer")
        self._orchestration = orchestration
        self._analyzer = analyzer
        self._discover_capabilities = discover
        self._profiles = tuple(routing_profiles)
        self._roles = tuple(roles)
        if project_context_builder is not None and not callable(project_context_builder):
            raise TypeError("project_context_builder must be callable")
        self._required_context_tokens = required_context_tokens
        self._project_context_builder = project_context_builder
        if (
            project_resource_compatibility_validator is not None
            and not callable(project_resource_compatibility_validator)
        ):
            raise TypeError("project_resource_compatibility_validator must be callable")
        self._project_resource_compatibility_validator = project_resource_compatibility_validator

    def analyze(
        self,
        task_id: str,
        *,
        expected_version: int,
        actor: str = "orchestrator",
    ) -> TaskAnalysisResult:
        """Authorize, validate, persist advisory analysis, then enter PLANNING."""
        task = self._orchestration.get_task(task_id)
        if task.version != expected_version:
            raise ValueError(
                f"Task version changed: expected {expected_version}, found {task.version}"
            )
        if task.status != TaskStatus.CREATED:
            raise ValueError(f"Task must be CREATED before analysis, found {task.status}")

        if task.request.project_id is not None:
            if self._project_context_builder is None:
                raise RuntimeError(
                    "Project-scoped preparation requires trusted project context validation."
                )
            self._project_context_builder(task)

        validating = self._orchestration.transition_task(
            task_id,
            TaskStatus.VALIDATING,
            expected_version=task.version,
            reason="Task preparation analysis started",
            actor=actor,
        )
        try:
            analysis = analyze_task_request(task.request, self._analyzer)
        except Exception:
            # Do not leave a task indefinitely VALIDATING after analyzer failure.
            try:
                current = self._orchestration.get_task(task_id)
                if (
                    current.status == TaskStatus.VALIDATING
                    and current.version == validating.version
                ):
                    self._orchestration.transition_task(
                        task_id,
                        TaskStatus.FAILED,
                        expected_version=current.version,
                        reason="Task analysis failed validation or execution",
                        actor=actor,
                    )
            except Exception:
                # Preserve the original analyzer/validation exception.
                pass
            raise
        self._orchestration.record_task_analysis(
            task_id,
            analysis,
            expected_version=validating.version,
            actor=actor,
        )
        proposed = self._orchestration.get_task(task_id)
        expected_proposal_version = validating.version + 1
        if (
            proposed.status != TaskStatus.VALIDATING
            or proposed.version != expected_proposal_version
        ):
            raise ValueError("Task changed concurrently while analysis was being persisted")
        planning = self._orchestration.transition_task(
            task_id,
            TaskStatus.PLANNING,
            expected_version=expected_proposal_version,
            reason="Advisory analysis validated and persisted",
            actor=actor,
        )
        return TaskAnalysisResult(task=planning, analysis=analysis)

    def approve(
        self,
        task_id: str,
        analysis: TaskAnalysis,
        *,
        expected_version: int,
        approved_by: str,
        task_type: str | None,
        required_capabilities: tuple[str, ...],
        acceptance_criteria: tuple[str, ...],
    ) -> TaskApprovalResult:
        """Persist explicit reviewer-selected constraints for this exact analysis."""
        task = self._orchestration.get_task(task_id)
        if task.status != TaskStatus.PLANNING:
            raise ValueError(f"Task must be PLANNING before approval, found {task.status}")
        if task.version != expected_version:
            raise ValueError(
                f"Task version changed: expected {expected_version}, found {task.version}"
            )
        approval = approve_task_analysis(
            task.request,
            analysis,
            approved_by=approved_by,
            task_type=task_type,
            required_capabilities=required_capabilities,
            acceptance_criteria=acceptance_criteria,
        )
        self._orchestration.approve_task_analysis(
            task_id,
            analysis,
            approval,
            expected_version=expected_version,
        )
        return TaskApprovalResult(
            task=self._orchestration.get_task(task_id),
            approval=approval,
        )

    def prepare(
        self,
        task_id: str,
        analysis: TaskAnalysis,
        approval: ApprovedTaskAnalysis,
        *,
        expected_version: int,
        actor: str = "orchestrator",
    ) -> TaskSubmission:
        """Plan from verified targets and atomically queue; never dispatch."""
        task = self._orchestration.get_task(task_id)
        if task.status != TaskStatus.PLANNING:
            raise ValueError(f"Task must be PLANNING before preparation, found {task.status}")
        if task.version != expected_version:
            raise ValueError(
                f"Task version changed: expected {expected_version}, found {task.version}"
            )
        validate_approved_task_analysis(task.request, analysis, approval)
        if task.request.project_id is not None:
            if self._project_context_builder is None:
                raise RuntimeError(
                    "Project-scoped preparation requires trusted project context validation."
                )
            self._project_context_builder(task)
        inventory = self._discover_capabilities()
        plan = build_approved_discovered_execution_plan(
            inventory=inventory,
            profiles=self._profiles,
            roles=self._roles,
            approval=approval,
            required_context_tokens=self._required_context_tokens,
        )
        selected = plan.route.selected
        if (
            task.request.project_id is not None
            and selected is not None
            and self._project_resource_compatibility_validator is not None
        ):
            self._project_resource_compatibility_validator(
                task, selected.harness_id
            )
        return self._orchestration.prepare_execution(
            task_id,
            plan,
            expected_version=expected_version,
            actor=actor,
            approved_analysis=approval,
            task_analysis=analysis,
        )
