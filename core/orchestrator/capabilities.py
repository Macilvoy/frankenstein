"""Evidence-backed discovery of executable harness/model combinations.

This module deliberately does not invent model capabilities, quality scores,
latency, cost, or execution compatibility. Those facts must come from explicit
providers and verified evidence before a target can be used for routing.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence

from integrations.contracts import (
    AvailabilityStatus,
    ExecutionCompatibility,
    HarnessInspection,
    ModelDescriptor,
    EvidenceStatus,
)
from integrations.registry import HarnessRegistry


class ModelCatalogProvider(Protocol):
    """Read-only source of models known to a particular harness."""

    def list_models(self, harness_id: str) -> Sequence[ModelDescriptor]:
        ...


class CompatibilityProvider(Protocol):
    """Evidence source proving a model can be used through a harness."""

    def resolve(
        self,
        harness: HarnessInspection,
        model: ModelDescriptor,
    ) -> ExecutionCompatibility:
        ...


@dataclass(frozen=True, slots=True)
class DiscoveredExecutionTarget:
    """A model/harness pair whose compatibility has been explicitly verified."""

    harness: HarnessInspection
    model: ModelDescriptor
    compatibility: ExecutionCompatibility
    verified_capabilities: frozenset[str]

    def __post_init__(self) -> None:
        if self.compatibility.compatible is not True:
            raise ValueError("Execution target compatibility must be verified")
        if self.harness.availability is not AvailabilityStatus.AVAILABLE:
            raise ValueError("Execution target harness must be available")


@dataclass(frozen=True, slots=True)
class CapabilityInventory:
    """Immutable snapshot of verified targets and bounded discovery diagnostics."""

    targets: tuple[DiscoveredExecutionTarget, ...] = ()
    harness_inspections: tuple[HarnessInspection, ...] = ()
    diagnostics: tuple[str, ...] = ()


class CapabilityCatalog:
    """Build an evidence-backed inventory without starting model executions."""

    def __init__(
        self,
        *,
        registry: HarnessRegistry,
        model_provider: ModelCatalogProvider | None = None,
        compatibility_provider: CompatibilityProvider | None = None,
    ) -> None:
        if registry is None:
            raise ValueError("registry is required")
        if (model_provider is None) != (compatibility_provider is None):
            raise ValueError(
                "Model and compatibility providers must be configured together"
            )
        self._registry = registry
        self._models = model_provider
        self._compatibility = compatibility_provider

    def discover(self) -> CapabilityInventory:
        inspections: list[HarnessInspection] = []
        targets: list[DiscoveredExecutionTarget] = []
        diagnostics: list[str] = []

        for adapter in self._registry.list_adapters():
            try:
                inspection = adapter.inspect()
            except Exception as exc:
                diagnostics.append(
                    f"{adapter.identifier}: inspection failed ({type(exc).__name__})"
                )
                continue

            if not isinstance(inspection, HarnessInspection):
                diagnostics.append(
                    f"{adapter.identifier}: inspection returned an invalid result"
                )
                continue
            if inspection.descriptor.identifier.casefold() != adapter.identifier.casefold():
                diagnostics.append(
                    f"{adapter.identifier}: inspection identity mismatch"
                )
                continue
            if inspection.descriptor.availability is not inspection.availability:
                diagnostics.append(
                    f"{adapter.identifier}: inconsistent inspection availability"
                )
                continue

            inspections.append(inspection)
            if (
                inspection.availability is not AvailabilityStatus.AVAILABLE
                or inspection.descriptor.availability is not AvailabilityStatus.AVAILABLE
            ):
                diagnostics.append(
                    f"{adapter.identifier}: harness is not confirmed available"
                )
                continue

            if self._models is None or self._compatibility is None:
                continue

            try:
                models = self._models.list_models(adapter.identifier)
            except Exception as exc:
                diagnostics.append(
                    f"{adapter.identifier}: model discovery failed ({type(exc).__name__})"
                )
                continue

            if not isinstance(models, (tuple, list)):
                diagnostics.append(
                    f"{adapter.identifier}: model provider returned an invalid collection"
                )
                continue

            seen_models: set[str] = set()
            for model in models:
                if not isinstance(model, ModelDescriptor):
                    diagnostics.append(
                        f"{adapter.identifier}: invalid model descriptor ignored"
                    )
                    continue
                model_key = model.identifier.casefold()
                if model_key in seen_models:
                    diagnostics.append(
                        f"{adapter.identifier}: duplicate model {model.identifier!r} ignored"
                    )
                    continue
                seen_models.add(model_key)

                try:
                    compatibility = self._compatibility.resolve(inspection, model)
                except Exception as exc:
                    diagnostics.append(
                        f"{adapter.identifier}/{model.identifier}: "
                        f"compatibility check failed ({type(exc).__name__})"
                    )
                    continue

                if not isinstance(compatibility, ExecutionCompatibility):
                    diagnostics.append(
                        f"{adapter.identifier}/{model.identifier}: "
                        "compatibility provider returned an invalid result"
                    )
                    continue
                if (
                    compatibility.harness_id.casefold() != adapter.identifier.casefold()
                    or compatibility.model_id.casefold() != model.identifier.casefold()
                    or compatibility.provider_id.casefold() != model.provider.casefold()
                ):
                    diagnostics.append(
                        f"{adapter.identifier}/{model.identifier}: compatibility identity mismatch"
                    )
                    continue
                if compatibility.compatible is not True:
                    diagnostics.append(
                        f"{adapter.identifier}/{model.identifier}: compatibility not verified"
                    )
                    continue

                verified = {
                    item.capability
                    for item in (*model.capabilities, *compatibility.capabilities)
                    if item.status is EvidenceStatus.VERIFIED
                }
                targets.append(
                    DiscoveredExecutionTarget(
                        harness=inspection,
                        model=model,
                        compatibility=compatibility,
                        verified_capabilities=frozenset(verified),
                    )
                )

        return CapabilityInventory(
            targets=tuple(targets),
            harness_inspections=tuple(inspections),
            diagnostics=tuple(diagnostics),
        )
