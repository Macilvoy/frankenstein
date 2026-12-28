"""Deterministic role assignment, execution routing, retry and escalation policies.

This module plans execution. It deliberately does not execute harnesses or models.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Mapping, Sequence


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _normalise(value: str) -> str:
    return value.strip().casefold().replace("_", "-").replace(" ", "-")


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    retryable_failure_categories: frozenset[str] = frozenset({
        "timeout", "rate-limit", "transient", "connection",
        "worker-lost", "provider-unavailable", "temporary",
    })
    base_delay_seconds: float = 2.0
    max_delay_seconds: float = 120.0
    multiplier: float = 2.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.base_delay_seconds < 0 or self.max_delay_seconds < 0:
            raise ValueError("retry delays cannot be negative")
        if self.multiplier < 1:
            raise ValueError("multiplier must be at least 1")
        if self.base_delay_seconds > self.max_delay_seconds:
            raise ValueError("base delay cannot exceed maximum delay")
        object.__setattr__(
            self, "retryable_failure_categories",
            frozenset(_normalise(x) for x in self.retryable_failure_categories),
        )


@dataclass(frozen=True, slots=True)
class RetryDecision:
    allowed: bool
    attempt_number: int
    next_retry_at: datetime | None
    delay_seconds: float
    reason: str


def evaluate_retry(
    policy: RetryPolicy,
    *,
    attempt_number: int,
    failure_category: str | None,
    now: datetime | None = None,
    explicit_retry: bool = False,
) -> RetryDecision:
    """Evaluate a failed attempt. attempt_number is 1-based."""
    if attempt_number < 1:
        raise ValueError("attempt_number must be 1-based")
    if now is None:
        now = _utc_now()
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")

    category = _normalise(failure_category or "unknown")
    if attempt_number >= policy.max_attempts:
        return RetryDecision(False, attempt_number, None, 0.0, "attempt_limit_reached")
    if category not in policy.retryable_failure_categories and not explicit_retry:
        return RetryDecision(False, attempt_number, None, 0.0, "failure_not_retryable")

    delay = min(
        policy.base_delay_seconds * (policy.multiplier ** (attempt_number - 1)),
        policy.max_delay_seconds,
    )
    return RetryDecision(
        True, attempt_number + 1, now + timedelta(seconds=delay),
        delay, "explicit_retry" if explicit_retry else "retryable_failure",
    )


@dataclass(frozen=True, slots=True)
class RoleDefinition:
    id: str
    capabilities: frozenset[str] = frozenset()
    task_types: frozenset[str] = frozenset()
    priority: int = 0
    description: str = ""

    def __post_init__(self) -> None:
        if not self.id.strip():
            raise ValueError("role id cannot be empty")
        object.__setattr__(self, "capabilities",
                           frozenset(_normalise(x) for x in self.capabilities))
        object.__setattr__(self, "task_types",
                           frozenset(_normalise(x) for x in self.task_types))


@dataclass(frozen=True, slots=True)
class RoleAssignment:
    role_id: str
    matched_capabilities: tuple[str, ...]
    score: float
    rationale: str


def assign_role(
    roles: Sequence[RoleDefinition],
    *,
    required_capabilities: Iterable[str] = (),
    task_type: str | None = None,
) -> RoleAssignment | None:
    required = frozenset(_normalise(x) for x in required_capabilities)
    kind = _normalise(task_type) if task_type else None
    eligible: list[tuple[float, int, str, RoleDefinition, tuple[str, ...]]] = []

    for role in roles:
        matched = tuple(sorted(required & role.capabilities))
        if not required.issubset(role.capabilities):
            continue
        if kind and role.task_types and kind not in role.task_types:
            continue
        # Stable tie-breaks make plans reproducible.
        score = float(len(matched) * 100 + role.priority)
        eligible.append((score, role.priority, role.id, role, matched))

    if not eligible:
        return None
    score, _, _, role, matched = sorted(
        eligible, key=lambda item: (-item[0], -item[1], item[2])
    )[0]
    return RoleAssignment(
        role.id, matched, score,
        "required capabilities satisfied; deterministic priority selection",
    )


@dataclass(frozen=True, slots=True)
class RoutingCandidate:
    harness_id: str
    model_id: str
    capabilities: frozenset[str] = frozenset()
    available: bool = True
    local: bool = True
    quality_score: float = 0.5
    latency_seconds: float = 60.0
    estimated_cost: float = 0.0
    max_context_tokens: int | None = None
    max_output_tokens: int | None = None
    metadata: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.harness_id.strip() or not self.model_id.strip():
            raise ValueError("harness_id and model_id are required")
        object.__setattr__(self, "capabilities",
                           frozenset(_normalise(x) for x in self.capabilities))
        if not 0.0 <= self.quality_score <= 1.0:
            raise ValueError("quality_score must be between 0 and 1")
        if self.latency_seconds < 0 or self.estimated_cost < 0:
            raise ValueError("latency and cost cannot be negative")
        if self.max_context_tokens is not None and self.max_context_tokens < 1:
            raise ValueError("max_context_tokens must be positive")
        if self.max_output_tokens is not None and self.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be positive")


@dataclass(frozen=True, slots=True)
class RoutingPolicy:
    prefer_local: bool = True
    minimum_quality: float = 0.0
    required_capabilities: frozenset[str] = frozenset()
    required_context_tokens: int = 0
    quality_weight: float = 0.60
    locality_weight: float = 0.20
    latency_weight: float = 0.10
    cost_weight: float = 0.10

    def __post_init__(self) -> None:
        if not 0 <= self.minimum_quality <= 1:
            raise ValueError("minimum_quality must be between 0 and 1")
        if self.required_context_tokens < 0:
            raise ValueError("required_context_tokens cannot be negative")
        weights = (
            self.quality_weight, self.locality_weight,
            self.latency_weight, self.cost_weight,
        )
        if any(x < 0 for x in weights) or sum(weights) <= 0:
            raise ValueError("routing weights must be nonnegative and nonzero")
        object.__setattr__(self, "required_capabilities",
                           frozenset(_normalise(x) for x in self.required_capabilities))


@dataclass(frozen=True, slots=True)
class RouteDecision:
    selected: RoutingCandidate | None
    score: float | None
    considered_count: int
    rejected: Mapping[str, str]
    rationale: str


def select_route(
    candidates: Sequence[RoutingCandidate],
    policy: RoutingPolicy,
) -> RouteDecision:
    rejected: dict[str, str] = {}
    eligible: list[tuple[float, str, str, RoutingCandidate]] = []

    max_latency = max((c.latency_seconds for c in candidates), default=1.0) or 1.0
    max_cost = max((c.estimated_cost for c in candidates), default=1.0) or 1.0
    weights_total = (
        policy.quality_weight + policy.locality_weight
        + policy.latency_weight + policy.cost_weight
    )

    for candidate in candidates:
        key = f"{candidate.harness_id}/{candidate.model_id}"
        if not candidate.available:
            rejected[key] = "unavailable"
            continue
        if candidate.quality_score < policy.minimum_quality:
            rejected[key] = "below_minimum_quality"
            continue
        if not policy.required_capabilities.issubset(candidate.capabilities):
            rejected[key] = "missing_required_capability"
            continue
        if (
            candidate.max_context_tokens is not None
            and candidate.max_context_tokens < policy.required_context_tokens
        ):
            rejected[key] = "insufficient_context_capacity"
            continue

        quality = candidate.quality_score
        locality = 1.0 if candidate.local else 0.0
        latency = 1.0 - min(candidate.latency_seconds / max_latency, 1.0)
        cost = 1.0 - min(candidate.estimated_cost / max_cost, 1.0)
        if not policy.prefer_local:
            locality = 0.5
        score = (
            quality * policy.quality_weight
            + locality * policy.locality_weight
            + latency * policy.latency_weight
            + cost * policy.cost_weight
        ) / weights_total
        eligible.append((score, candidate.harness_id, candidate.model_id, candidate))

    if not eligible:
        return RouteDecision(
            None, None, len(candidates), rejected,
            "no available candidate satisfies routing constraints",
        )
    score, _, _, selected = sorted(
        eligible, key=lambda item: (-item[0], item[1], item[2])
    )[0]
    return RouteDecision(
        selected, score, len(candidates), rejected,
        "highest-scoring eligible candidate selected",
    )


@dataclass(frozen=True, slots=True)
class EscalationPolicy:
    escalate_when_no_route: bool = True
    escalate_when_retries_exhausted: bool = True
    escalate_below_quality: float | None = None
    escalate_on_failure_categories: frozenset[str] = frozenset({
        "invalid-output", "quality-failure", "repeated-failure",
    })
    prefer_cloud_on_escalation: bool = True

    def __post_init__(self) -> None:
        if self.escalate_below_quality is not None and not (
            0 <= self.escalate_below_quality <= 1
        ):
            raise ValueError("escalate_below_quality must be between 0 and 1")
        object.__setattr__(
            self, "escalate_on_failure_categories",
            frozenset(_normalise(x) for x in self.escalate_on_failure_categories),
        )


@dataclass(frozen=True, slots=True)
class EscalationDecision:
    required: bool
    reason: str | None
    prefer_cloud: bool
    recommended_action: str


def evaluate_escalation(
    policy: EscalationPolicy,
    *,
    route: RouteDecision | None = None,
    retry: RetryDecision | None = None,
    failure_category: str | None = None,
    quality_score: float | None = None,
) -> EscalationDecision:
    category = _normalise(failure_category or "")
    reason: str | None = None

    if policy.escalate_when_no_route and route is not None and route.selected is None:
        reason = "no_eligible_route"
    elif (
        policy.escalate_when_retries_exhausted
        and retry is not None and not retry.allowed
        and retry.reason == "attempt_limit_reached"
    ):
        reason = "retry_limit_reached"
    elif category in policy.escalate_on_failure_categories:
        reason = f"failure_category:{category}"
    elif (
        policy.escalate_below_quality is not None
        and quality_score is not None
        and quality_score < policy.escalate_below_quality
    ):
        reason = "quality_below_threshold"

    return EscalationDecision(
        reason is not None, reason, policy.prefer_cloud_on_escalation,
        "escalate" if reason is not None else "continue",
    )


@dataclass(frozen=True, slots=True)
class ExecutionPlan:
    role: RoleAssignment | None
    route: RouteDecision
    escalation: EscalationDecision
    created_at: datetime
    plan_version: int = 1
    approved_analysis_fingerprint: str | None = None
    approved_request_fingerprint: str | None = None


def build_execution_plan(
    *,
    roles: Sequence[RoleDefinition],
    candidates: Sequence[RoutingCandidate],
    required_capabilities: Iterable[str] = (),
    task_type: str | None = None,
    routing_policy: RoutingPolicy | None = None,
    escalation_policy: EscalationPolicy | None = None,
    required_context_tokens: int = 0,
) -> ExecutionPlan:
    routing_policy = routing_policy or RoutingPolicy(
        required_capabilities=frozenset(required_capabilities),
        required_context_tokens=required_context_tokens,
    )
    escalation_policy = escalation_policy or EscalationPolicy()
    role = assign_role(
        roles, required_capabilities=required_capabilities, task_type=task_type
    )
    route = select_route(candidates, routing_policy)
    escalation = evaluate_escalation(escalation_policy, route=route)
    if role is None and not escalation.required:
        escalation = EscalationDecision(
            True, "no_eligible_role",
            escalation_policy.prefer_cloud_on_escalation, "escalate",
        )
    return ExecutionPlan(role, route, escalation, _utc_now())
