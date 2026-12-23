from __future__ import annotations

from dataclasses import replace

import pytest

from core.orchestrator.capabilities import CapabilityInventory, DiscoveredExecutionTarget
from core.orchestrator.models import TaskRecord, TaskRequest, TaskStatus
from core.orchestrator.planning import RoleDefinition, RoutingCandidate
from core.orchestrator.preparation import TaskPreparationCoordinator
from core.orchestrator.service import (
    OrchestrationService,
    OrchestrationServiceError,
    TaskSubmission,
)
from core.orchestrator.task_analysis import TaskAnalysis, TaskEvidence
from integrations.contracts import (
    AvailabilityStatus,
    ExecutionCompatibility,
    HarnessDescriptor,
    HarnessInspection,
    ModelDescriptor,
)


class _Analyzer:
    def analyze(self, request):
        return TaskAnalysis(
            suggested_task_type="implementation",
            suggested_capabilities=("coding",),
            evidence=(TaskEvidence("request", request.request, 0, len(request.request)),),
            analyzer_id="fixture",
        )


class _Catalog:
    def discover(self):
        harness = HarnessInspection(
            descriptor=HarnessDescriptor(
                identifier="fake",
                display_name="Fake",
                availability=AvailabilityStatus.AVAILABLE,
            ),
            availability=AvailabilityStatus.AVAILABLE,
        )
        model = ModelDescriptor(
            identifier="model-a",
            provider="local",
            context_window=32768,
        )
        compatibility = ExecutionCompatibility(
            harness_id="fake",
            model_id="model-a",
            provider_id="local",
            compatible=True,
        )
        return CapabilityInventory(targets=(
            DiscoveredExecutionTarget(
                harness=harness,
                model=model,
                compatibility=compatibility,
                verified_capabilities=frozenset({"coding"}),
            ),
        ))


class _Orchestration:
    def __init__(self):
        self.task = TaskRecord(request=TaskRequest("Build app"))

    def get_task(self, task_id):
        assert task_id == self.task.id
        return self.task

    def transition_task(self, task_id, target, *, expected_version, reason, actor):
        assert self.task.version == expected_version
        self.task = replace(
            self.task, status=target, version=self.task.version + 1,
        )
        return self.task

    def record_task_analysis(self, task_id, analysis, *, expected_version, actor):
        assert self.task.version == expected_version
        self.task = replace(self.task, version=self.task.version + 1)
        self.analysis = analysis

    def approve_task_analysis(self, task_id, analysis, approval, *, expected_version):
        assert self.task.version == expected_version
        assert analysis is self.analysis
        self.task = replace(self.task, version=self.task.version + 1)
        self.approval = approval

    def prepare_execution(
        self, task_id, plan, *, expected_version, actor,
        approved_analysis, task_analysis,
    ):
        assert self.task.version == expected_version
        assert approved_analysis is self.approval
        assert task_analysis is self.analysis
        assert plan.route.selected.harness_id == "fake"
        assert plan.role.role_id == "coder"
        self.task = replace(
            self.task, status=TaskStatus.READY, version=self.task.version + 1,
            attempt_count=1,
        )
        return TaskSubmission(task=self.task, plan=plan)


def _coordinator(orchestration, project_context_builder=None):
    return TaskPreparationCoordinator(
        orchestration=orchestration,
        analyzer=_Analyzer(),
        capability_catalog=_Catalog(),
        routing_profiles=(RoutingCandidate(
            "fake", "model-a", quality_score=0.9,
            latency_seconds=1.0, estimated_cost=0.0,
        ),),
        roles=(RoleDefinition(
            "coder",
            capabilities=frozenset({"coding"}),
            task_types=frozenset({"implementation"}),
        ),),
        project_context_builder=project_context_builder,
    )


def test_preparation_workflow_requires_explicit_approval_and_only_queues():
    orchestration = _Orchestration()
    coordinator = _coordinator(orchestration)

    analyzed = coordinator.analyze(
        orchestration.task.id, expected_version=0, actor="operator",
    )
    assert analyzed.task.status == TaskStatus.PLANNING
    assert analyzed.task.version == 3
    assert analyzed.analysis.suggested_capabilities == ("coding",)

    approved = coordinator.approve(
        orchestration.task.id,
        analyzed.analysis,
        expected_version=3,
        approved_by="operator",
        task_type="implementation",
        required_capabilities=("coding",),
        acceptance_criteria=("Tests pass",),
    )
    assert approved.task.status == TaskStatus.PLANNING
    assert approved.task.version == 4

    submission = coordinator.prepare(
        orchestration.task.id,
        analyzed.analysis,
        approved.approval,
        expected_version=approved.task.version,
        actor="operator",
    )
    assert submission.task.status == TaskStatus.READY
    assert submission.task.attempt_count == 1
    assert submission.plan.approved_analysis_fingerprint == approved.approval.analysis_fingerprint


def test_analysis_rejects_stale_task_version_before_running_analyzer():
    orchestration = _Orchestration()
    coordinator = _coordinator(orchestration)

    with pytest.raises(ValueError, match="version changed"):
        coordinator.analyze(orchestration.task.id, expected_version=9)



def test_analysis_failure_moves_validating_task_to_failed():
    orchestration = _Orchestration()

    class BrokenAnalyzer:
        def analyze(self, request):
            raise RuntimeError("analysis unavailable")

    coordinator = TaskPreparationCoordinator(
        orchestration=orchestration,
        analyzer=BrokenAnalyzer(),
        capability_catalog=_Catalog(),
        routing_profiles=(),
        roles=(),
    )
    with pytest.raises(RuntimeError, match="analysis unavailable"):
        coordinator.analyze(orchestration.task.id, expected_version=0)
    assert orchestration.task.status == TaskStatus.FAILED


def test_service_transition_task_uses_repository_state_machine_and_version():
    class Repository:
        def __init__(self):
            self.task = TaskRecord(request=TaskRequest("Build app"))

        def get_task(self, task_id):
            assert task_id == self.task.id
            return self.task

        def transition(self, task_id, *, expected_version, target, reason, actor, explicit_retry):
            assert self.task.version == expected_version
            assert reason
            assert actor == "operator"
            self.task = replace(
                self.task, status=target, version=self.task.version + 1,
            )

    repository = Repository()
    service = OrchestrationService(task_repository=repository)
    updated = service.transition_task(
        repository.task.id,
        TaskStatus.VALIDATING,
        expected_version=0,
        reason="Begin preparation",
        actor="operator",
    )
    assert updated.status == TaskStatus.VALIDATING
    assert updated.version == 1

    with pytest.raises(OrchestrationServiceError, match="version changed"):
        service.transition_task(
            repository.task.id,
            TaskStatus.PLANNING,
            expected_version=0,
            reason="Stale transition",
            actor="operator",
        )


def test_project_scoped_analysis_validates_context_before_state_transition():
    orchestration = _Orchestration()
    orchestration.task = replace(
        orchestration.task,
        request=TaskRequest("Build app", project_id="trendscope"),
    )
    calls = []
    coordinator = _coordinator(
        orchestration,
        project_context_builder=lambda task: calls.append(task.request.project_id),
    )

    analyzed = coordinator.analyze(
        orchestration.task.id, expected_version=0, actor="operator",
    )
    approved = coordinator.approve(
        orchestration.task.id,
        analyzed.analysis,
        expected_version=analyzed.task.version,
        approved_by="operator",
        task_type="implementation",
        required_capabilities=("coding",),
        acceptance_criteria=("Tests pass",),
    )
    prepared = coordinator.prepare(
        orchestration.task.id,
        analyzed.analysis,
        approved.approval,
        expected_version=approved.task.version,
        actor="operator",
    )

    assert calls == ["trendscope", "trendscope"]
    assert analyzed.task.status == TaskStatus.PLANNING
    assert prepared.task.status == TaskStatus.READY


def test_project_scoped_analysis_fails_closed_without_context_validator():
    orchestration = _Orchestration()
    orchestration.task = replace(
        orchestration.task,
        request=TaskRequest("Build app", project_id="trendscope"),
    )
    coordinator = _coordinator(orchestration)

    with pytest.raises(RuntimeError, match="trusted project context"):
        coordinator.analyze(orchestration.task.id, expected_version=0)

    assert orchestration.task.status == TaskStatus.CREATED


def test_prepare_rejects_project_resource_incompatible_with_selected_harness():
    orchestration = _Orchestration()
    orchestration.task = replace(
        orchestration.task,
        request=TaskRequest("Build app", project_id="sample-project"),
    )
    calls = []

    def reject_harness(task, harness_id):
        calls.append((task.request.project_id, harness_id))
        raise RuntimeError("resource does not support selected harness")

    coordinator = TaskPreparationCoordinator(
        orchestration=orchestration,
        analyzer=_Analyzer(),
        capability_catalog=_Catalog(),
        routing_profiles=(RoutingCandidate(
            "fake", "model-a", quality_score=0.9,
            latency_seconds=1.0, estimated_cost=0.0,
        ),),
        roles=(RoleDefinition(
            "coder", capabilities=frozenset({"coding"}),
            task_types=frozenset({"implementation"}),
        ),),
        project_context_builder=lambda task: None,
        project_resource_compatibility_validator=reject_harness,
    )
    analyzed = coordinator.analyze(orchestration.task.id, expected_version=0)
    approved = coordinator.approve(
        orchestration.task.id, analyzed.analysis,
        expected_version=analyzed.task.version,
        approved_by="operator", task_type="implementation",
        required_capabilities=("coding",), acceptance_criteria=("Tests pass",),
    )

    with pytest.raises(RuntimeError, match="does not support selected harness"):
        coordinator.prepare(
            orchestration.task.id, analyzed.analysis, approved.approval,
            expected_version=approved.task.version,
        )

    assert calls == [("sample-project", "fake")]
    assert orchestration.task.status == TaskStatus.PLANNING
