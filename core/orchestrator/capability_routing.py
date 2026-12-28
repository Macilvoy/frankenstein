"""Safe bridge from verified capability discovery into routing candidates.

Routing metrics remain explicit caller inputs. This module never invents quality,
latency, cost, locality, or model capacity.
"""
from __future__ import annotations

from collections.abc import Sequence

from core.orchestrator.capabilities import CapabilityInventory
from core.orchestrator.planning import RoutingCandidate


def build_routing_candidates(
    inventory: CapabilityInventory,
    profiles: Sequence[RoutingCandidate],
) -> tuple[RoutingCandidate, ...]:
    """Bind explicit routing profiles to discovered, verified targets.

    A profile supplies routing metrics; discovery supplies identity, availability,
    verified capabilities, and model context when known. Profiles cannot add
    capabilities or make an undiscovered target routable.
    """
    if not isinstance(inventory, CapabilityInventory):
        raise TypeError("inventory must be a CapabilityInventory")
    if not isinstance(profiles, (tuple, list)):
        raise TypeError("profiles must be a tuple or list")

    discovered = {
        (target.harness.descriptor.identifier.casefold(), target.model.identifier.casefold()): target
        for target in inventory.targets
    }
    supplied: dict[tuple[str, str], RoutingCandidate] = {}
    for profile in profiles:
        if not isinstance(profile, RoutingCandidate):
            raise TypeError("every routing profile must be a RoutingCandidate")
        key = (profile.harness_id.casefold(), profile.model_id.casefold())
        if key in supplied:
            raise ValueError("duplicate routing profile for execution target")
        if key not in discovered:
            raise ValueError("routing profile does not match a verified execution target")
        supplied[key] = profile

    candidates: list[RoutingCandidate] = []
    for key, target in discovered.items():
        profile = supplied.get(key)
        if profile is None:
            continue
        model_context = target.model.context_window
        candidates.append(
            RoutingCandidate(
                harness_id=target.harness.descriptor.identifier,
                model_id=target.model.identifier,
                capabilities=target.verified_capabilities,
                available=True,
                local=(
                    target.model.local
                    if target.model.local is not None
                    else profile.local
                ),
                quality_score=profile.quality_score,
                latency_seconds=profile.latency_seconds,
                estimated_cost=profile.estimated_cost,
                max_context_tokens=(
                    model_context
                    if model_context is not None
                    else profile.max_context_tokens
                ),
                max_output_tokens=(
                    target.model.max_output_tokens
                    if target.model.max_output_tokens is not None
                    else profile.max_output_tokens
                ),
                metadata=dict(profile.metadata),
            )
        )
    return tuple(candidates)
