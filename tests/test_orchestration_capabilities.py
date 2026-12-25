from __future__ import annotations

from dataclasses import dataclass

from core.orchestrator.capabilities import CapabilityCatalog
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


@dataclass
class FakeAdapter:
    identifier: str = "fake"
    inspection: object | None = None
    error: Exception | None = None

    def inspect(self):
        if self.error:
            raise self.error
        return self.inspection

    def start(self, request):
        raise NotImplementedError

    def get_result(self, execution_id):
        raise NotImplementedError

    def cancel(self, execution_id):
        raise NotImplementedError


class FakeModels:
    def __init__(self, models):
        self.models = models

    def list_models(self, harness_id):
        return self.models


class FakeCompatibility:
    def __init__(self, result=None):
        self.result = result

    def resolve(self, harness, model):
        return self.result or ExecutionCompatibility(
            harness_id=harness.descriptor.identifier,
            model_id=model.identifier,
            provider_id=model.provider,
            compatible=True,
            capabilities=(
                CapabilityEvidence(
                    "tool-use", EvidenceStatus.VERIFIED, source="test"
                ),
            ),
        )


def _inspection(identifier="fake", availability=AvailabilityStatus.AVAILABLE):
    return HarnessInspection(
        descriptor=HarnessDescriptor(
            identifier=identifier,
            display_name="Fake",
            availability=availability,
            capabilities=(
                CapabilityEvidence(
                    "non_interactive_execution",
                    EvidenceStatus.VERIFIED,
                    source="test",
                ),
            ),
        ),
        availability=availability,
    )


def _registry(adapter):
    return HarnessRegistry(
        specs=(HarnessSpec("fake", "Fake"),),
        adapters=(adapter,),
    )


def test_catalog_discovers_only_verified_compatible_model_targets():
    adapter = FakeAdapter(inspection=_inspection())
    model = ModelDescriptor(
        identifier="model-a",
        provider="local",
        context_window=32768,
        local=True,
        capabilities=(
            CapabilityEvidence("coding", EvidenceStatus.VERIFIED, source="test"),
            CapabilityEvidence("research", EvidenceStatus.DETECTED, source="test"),
        ),
    )
    catalog = CapabilityCatalog(
        registry=_registry(adapter),
        model_provider=FakeModels((model,)),
        compatibility_provider=FakeCompatibility(),
    )

    inventory = catalog.discover()

    assert len(inventory.harness_inspections) == 1
    assert len(inventory.targets) == 1
    target = inventory.targets[0]
    assert target.model.identifier == "model-a"
    assert target.model.context_window == 32768
    assert target.verified_capabilities == frozenset({"coding", "tool-use"})
    assert "research" not in target.verified_capabilities


def test_catalog_does_not_invent_model_targets_without_providers():
    inventory = CapabilityCatalog(
        registry=_registry(FakeAdapter(inspection=_inspection()))
    ).discover()

    assert len(inventory.harness_inspections) == 1
    assert inventory.targets == ()


def test_catalog_excludes_harnesses_that_are_not_confirmed_available():
    adapter = FakeAdapter(
        inspection=_inspection(availability=AvailabilityStatus.UNKNOWN)
    )
    inventory = CapabilityCatalog(
        registry=_registry(adapter),
        model_provider=FakeModels((
            ModelDescriptor(identifier="model-a", provider="local"),
        )),
        compatibility_provider=FakeCompatibility(),
    ).discover()

    assert inventory.targets == ()
    assert any("not confirmed available" in item for item in inventory.diagnostics)


def test_catalog_rejects_compatibility_identity_mismatch():
    adapter = FakeAdapter(inspection=_inspection())
    model = ModelDescriptor(identifier="model-a", provider="local")
    compatibility = ExecutionCompatibility(
        harness_id="other",
        model_id="model-a",
        provider_id="local",
        compatible=True,
    )
    inventory = CapabilityCatalog(
        registry=_registry(adapter),
        model_provider=FakeModels((model,)),
        compatibility_provider=FakeCompatibility(compatibility),
    ).discover()

    assert inventory.targets == ()
    assert any("identity mismatch" in item for item in inventory.diagnostics)


def test_catalog_rejects_unverified_compatibility():
    adapter = FakeAdapter(inspection=_inspection())
    model = ModelDescriptor(identifier="model-a", provider="local")
    compatibility = ExecutionCompatibility(
        harness_id="fake",
        model_id="model-a",
        provider_id="local",
        compatible=None,
    )
    inventory = CapabilityCatalog(
        registry=_registry(adapter),
        model_provider=FakeModels((model,)),
        compatibility_provider=FakeCompatibility(compatibility),
    ).discover()

    assert inventory.targets == ()
    assert any("not verified" in item for item in inventory.diagnostics)


def test_catalog_records_adapter_inspection_failures_without_aborting():
    adapter = FakeAdapter(error=RuntimeError("private diagnostic"))
    inventory = CapabilityCatalog(registry=_registry(adapter)).discover()

    assert inventory.harness_inspections == ()
    assert inventory.targets == ()
    assert inventory.diagnostics == (
        "fake: inspection failed (RuntimeError)",
    )


def test_catalog_requires_model_and_compatibility_providers_together():
    try:
        CapabilityCatalog(
            registry=_registry(FakeAdapter(inspection=_inspection())),
            model_provider=FakeModels(()),
        )
    except ValueError as exc:
        assert "configured together" in str(exc)
    else:
        raise AssertionError("expected provider configuration validation")


def test_catalog_rejects_inconsistent_harness_availability_evidence():
    inspection = HarnessInspection(
        descriptor=HarnessDescriptor(
            identifier="fake",
            display_name="Fake",
            availability=AvailabilityStatus.UNKNOWN,
        ),
        availability=AvailabilityStatus.AVAILABLE,
    )
    inventory = CapabilityCatalog(
        registry=_registry(FakeAdapter(inspection=inspection))
    ).discover()

    assert inventory.targets == ()
    assert any(
        "inconsistent inspection availability" in item
        for item in inventory.diagnostics
    )
