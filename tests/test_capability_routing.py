from __future__ import annotations

import pytest

from core.orchestrator.capabilities import (
    CapabilityCatalog,
)
from core.orchestrator.capability_routing import build_routing_candidates
from core.orchestrator.planning import RoutingCandidate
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

    def __init__(self):
        self.inspection = HarnessInspection(
            descriptor=HarnessDescriptor(
                identifier="fake",
                display_name="Fake",
                availability=AvailabilityStatus.AVAILABLE,
            ),
            availability=AvailabilityStatus.AVAILABLE,
        )

    def inspect(self):
        return self.inspection

    def start(self, request):
        raise NotImplementedError

    def get_result(self, execution_id):
        raise NotImplementedError

    def cancel(self, execution_id):
        raise NotImplementedError


class Models:
    def list_models(self, harness_id):
        return (
            ModelDescriptor(
                identifier="model-a",
                provider="local",
                context_window=32768,
                max_output_tokens=8192,
                local=True,
                capabilities=(
                    CapabilityEvidence(
                        "coding", EvidenceStatus.VERIFIED, source="catalog"
                    ),
                    CapabilityEvidence(
                        "browser", EvidenceStatus.DETECTED, source="catalog"
                    ),
                ),
            ),
        )


class Compatibility:
    def resolve(self, harness, model):
        return ExecutionCompatibility(
            harness_id=harness.descriptor.identifier,
            model_id=model.identifier,
            provider_id=model.provider,
            compatible=True,
            capabilities=(
                CapabilityEvidence(
                    "tool-use", EvidenceStatus.VERIFIED, source="compatibility"
                ),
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


def test_profiles_are_bound_to_verified_identity_and_capabilities():
    profile = RoutingCandidate(
        harness_id="FAKE",
        model_id="MODEL-A",
        capabilities=frozenset({"invented"}),
        quality_score=0.82,
        latency_seconds=4.5,
        estimated_cost=0.02,
        max_context_tokens=8192,
        local=False,
    )

    (candidate,) = build_routing_candidates(_inventory(), (profile,))

    assert candidate.harness_id == "fake"
    assert candidate.model_id == "model-a"
    assert candidate.capabilities == frozenset({"coding", "tool-use"})
    assert candidate.available is True
    assert candidate.local is True
    assert candidate.quality_score == 0.82
    assert candidate.latency_seconds == 4.5
    assert candidate.estimated_cost == 0.02
    assert candidate.max_context_tokens == 32768
    assert candidate.max_output_tokens == 8192


def test_unknown_model_locality_comes_from_explicit_profile():
    inventory = _inventory()
    target = inventory.targets[0]
    from dataclasses import replace

    unknown_locality = replace(target.model, local=None)
    unknown_target = replace(target, model=unknown_locality)
    unknown_inventory = replace(inventory, targets=(unknown_target,))
    profile = RoutingCandidate("fake", "model-a", local=False)

    (candidate,) = build_routing_candidates(unknown_inventory, (profile,))

    assert candidate.local is False


def test_profiles_cannot_make_undiscovered_targets_routable():
    with pytest.raises(ValueError, match="verified execution target"):
        build_routing_candidates(
            _inventory(),
            (RoutingCandidate("other", "model-x"),),
        )


def test_duplicate_profiles_are_rejected():
    profile = RoutingCandidate("fake", "model-a")
    with pytest.raises(ValueError, match="duplicate"):
        build_routing_candidates(_inventory(), (profile, profile))


def test_missing_profile_does_not_create_a_candidate():
    assert build_routing_candidates(_inventory(), ()) == ()


def test_invalid_inventory_and_profile_collection_are_rejected():
    with pytest.raises(TypeError):
        build_routing_candidates(object(), ())
    with pytest.raises(TypeError):
        build_routing_candidates(_inventory(), iter(()))
    with pytest.raises(TypeError):
        build_routing_candidates(_inventory(), (object(),))
