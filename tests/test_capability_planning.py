from __future__ import annotations

from core.orchestrator.capabilities import CapabilityCatalog
from core.orchestrator.capability_planning import (
    build_discovered_execution_plan,
    build_approved_discovered_execution_plan,
)
from core.orchestrator.models import TaskRequest
from core.orchestrator.task_analysis import (
    TaskAnalysis, approve_task_analysis,
)
from core.orchestrator.planning import RoleDefinition, RoutingCandidate
from integrations.contracts import (
    AvailabilityStatus,
    CapabilityEvidence,
    EvidenceStatus,
    ExecutionCompatibility,
    HarnessDescriptor,
    HarnessInspection,
    ModelDescriptor,
)
from integrations.registry import HarnessRegistry, HarnessSpec


class Adapter:
    identifier = "fake"

    def inspect(self):
        return HarnessInspection(
            descriptor=HarnessDescriptor(
                identifier="fake",
                display_name="Fake",
                availability=AvailabilityStatus.AVAILABLE,
            ),
            availability=AvailabilityStatus.AVAILABLE,
        )

    def start(self, request):
        raise NotImplementedError

    def get_result(self, execution_id):
        raise NotImplementedError

    def cancel(self, execution_id):
        raise NotImplementedError


class Models:
    def list_models(self, harness_id):
        return (ModelDescriptor(
            identifier="model-a",
            provider="local",
            context_window=32768,
            local=True,
            capabilities=(
                CapabilityEvidence("coding", EvidenceStatus.VERIFIED, source="catalog"),
                CapabilityEvidence("browser", EvidenceStatus.DETECTED, source="catalog"),
            ),
        ),)


class Compatibility:
    def resolve(self, harness, model):
        return ExecutionCompatibility(
            harness_id=harness.descriptor.identifier,
            model_id=model.identifier,
            provider_id=model.provider,
            compatible=True,
            capabilities=(
                CapabilityEvidence("tool-use", EvidenceStatus.VERIFIED, source="compatibility"),
            ),
        )


def _inventory():
    registry = HarnessRegistry(
        specs=(HarnessSpec("fake", "Fake"),),
        adapters=(Adapter(),),
    )
    return CapabilityCatalog(
        registry=registry,
        model_provider=Models(),
        compatibility_provider=Compatibility(),
    ).discover()


def test_plan_uses_only_verified_inventory_capabilities():
    plan = build_discovered_execution_plan(
        inventory=_inventory(),
        profiles=(RoutingCandidate(
            "fake", "model-a",
            capabilities=frozenset({"invented"}),
            quality_score=0.9,
            latency_seconds=1.0,
            estimated_cost=0.0,
        ),),
        roles=(RoleDefinition(
            "coder",
            capabilities=frozenset({"coding"}),
            task_types=frozenset({"implementation"}),
        ),),
        required_capabilities=("coding",),
        task_type="implementation",
    )

    assert plan.role is not None
    assert plan.role.role_id == "coder"
    assert plan.route.selected is not None
    assert plan.route.selected.harness_id == "fake"
    assert plan.route.selected.capabilities == frozenset({"coding", "tool-use"})
    assert plan.escalation.required is False


def test_plan_escalates_when_required_capability_is_not_verified():
    plan = build_discovered_execution_plan(
        inventory=_inventory(),
        profiles=(RoutingCandidate("fake", "model-a"),),
        roles=(RoleDefinition("coder", capabilities=frozenset({"browser"})),),
        required_capabilities=("browser",),
    )

    assert plan.route.selected is None
    assert plan.escalation.required is True
    assert plan.escalation.reason == "no_eligible_route"


def test_plan_does_not_create_candidates_without_explicit_profiles():
    plan = build_discovered_execution_plan(
        inventory=_inventory(),
        profiles=(),
        roles=(RoleDefinition("general"),),
    )

    assert plan.route.selected is None
    assert plan.escalation.required is True



def test_approved_analysis_is_the_only_source_of_task_routing_constraints():
    request = TaskRequest("Build an implementation")
    analysis = TaskAnalysis(analyzer_id="fixture")
    approval = approve_task_analysis(
        request, analysis, approved_by="reviewer",
        task_type="implementation", required_capabilities=("coding",),
        acceptance_criteria=("Tests pass",),
    )
    plan = build_approved_discovered_execution_plan(
        inventory=_inventory(),
        profiles=(RoutingCandidate("fake", "model-a"),),
        roles=(RoleDefinition(
            "coder",
            capabilities=frozenset({"coding"}),
            task_types=frozenset({"implementation"}),
        ),),
        approval=approval,
    )

    assert plan.role is not None
    assert plan.role.role_id == "coder"
    assert plan.route.selected is not None
    assert plan.route.selected.capabilities == frozenset({"coding", "tool-use"})
    assert plan.approved_analysis_fingerprint == approval.analysis_fingerprint
    assert plan.approved_request_fingerprint == approval.request_fingerprint


def test_approved_analysis_rejects_unverified_capability_requirements():
    request = TaskRequest("Build an implementation")
    analysis = TaskAnalysis(analyzer_id="fixture")
    approval = approve_task_analysis(
        request, analysis, approved_by="reviewer",
        task_type="implementation", required_capabilities=("browser",),
        acceptance_criteria=(),
    )
    plan = build_approved_discovered_execution_plan(
        inventory=_inventory(),
        profiles=(RoutingCandidate("fake", "model-a"),),
        roles=(RoleDefinition("browser", capabilities=frozenset({"browser"})),),
        approval=approval,
    )

    assert plan.route.selected is None
    assert plan.escalation.required is True
