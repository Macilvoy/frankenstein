"""Planning entry point backed by an evidence-verified capability inventory."""
from __future__ import annotations

from collections.abc import Sequence

from core.orchestrator.capabilities import CapabilityInventory
from core.orchestrator.capability_routing import build_routing_candidates
from core.orchestrator.planning import (
    EscalationPolicy,
    ExecutionPlan,
    RoleDefinition,
    RoutingCandidate,
    RoutingPolicy,
    build_execution_plan,
)


def build_discovered_execution_plan(
    *,
    inventory: CapabilityInventory,
    profiles: Sequence[RoutingCandidate],
    roles: Sequence[RoleDefinition],
    required_capabilities: Sequence[str] = (),
    task_type: str | None = None,
    routing_policy: RoutingPolicy | None = None,
    escalation_policy: EscalationPolicy | None = None,
    required_context_tokens: int = 0,
) -> ExecutionPlan:
    """Plan only against verified targets; profiles supply routing measurements.

    This function intentionally requires task requirements and role definitions
    as explicit inputs. It does not infer intent from raw task text or invent
    capability requirements, model quality, latency, or cost.
    """
    candidates = build_routing_candidates(inventory, profiles)
    return build_execution_plan(
        roles=roles,
        candidates=candidates,
        required_capabilities=required_capabilities,
        task_type=task_type,
        routing_policy=routing_policy,
        escalation_policy=escalation_policy,
        required_context_tokens=required_context_tokens,
    )
