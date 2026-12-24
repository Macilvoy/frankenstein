"""Evidence-only feedback from evaluation results into routing profiles.

This module never changes active routing. It produces a candidate profile only
when quality, latency, cost, paired-sample, and decision evidence are complete.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass

from core.evaluation.contracts import TaskEvaluationMetrics, summarize_workflow_evaluations
from core.evaluation.decision import EvaluationDecision
from core.evaluation.live_executor import EvaluationRoute


@dataclass(frozen=True, slots=True)
class EvaluationRoutingFeedback:
    variant: str
    harness_id: str
    model_id: str
    eligible_for_operator_review: bool
    reasons: tuple[str, ...]
    sample_count: int
    paired_sample_count: int
    success_rate: float
    quality_score: float | None
    average_duration_ms: float | None
    cost_per_successful_task_usd: float | None
    evidence_run_ids: tuple[str, ...]
    candidate_profile: dict | None


def build_evaluation_routing_feedback(
    samples: tuple[TaskEvaluationMetrics, ...],
    *,
    baseline_variant: str,
    variant: str,
    route: EvaluationRoute,
    decision: EvaluationDecision,
    minimum_samples: int = 5,
) -> EvaluationRoutingFeedback:
    if not isinstance(samples, tuple) or any(not isinstance(item, TaskEvaluationMetrics) for item in samples):
        raise TypeError("samples must be a tuple of TaskEvaluationMetrics.")
    if not isinstance(route, EvaluationRoute):
        raise TypeError("route must be an EvaluationRoute.")
    if not isinstance(decision, EvaluationDecision):
        raise TypeError("decision must be an EvaluationDecision.")
    if isinstance(minimum_samples, bool) or not isinstance(minimum_samples, int) or not 2 <= minimum_samples <= 100000:
        raise ValueError("minimum_samples must be between 2 and 100000.")
    summary = summarize_workflow_evaluations(samples, variant=variant)
    paired_count = decision.paired_sample_count
    reasons = []
    if decision.status != "accepted":
        reasons.append("The paired regression decision is not accepted.")
    if paired_count < minimum_samples:
        reasons.append("The paired sample count is below the routing feedback minimum.")
    if summary.quality_measurement_sample_count != summary.sample_count or summary.average_quality_score is None:
        reasons.append("Complete quality measurements are required.")
    if summary.duration_measurement_sample_count != summary.sample_count or summary.average_duration_ms is None:
        reasons.append("Complete duration measurements are required.")
    if summary.cost_measurement_sample_count != summary.sample_count or summary.cost_per_successful_task_usd is None:
        reasons.append("Complete cost-per-successful-task measurements are required.")
    if summary.sample_count < minimum_samples:
        reasons.append("The candidate variant has too few measured runs.")
    profile = None
    if not reasons:
        profile = {
            "harness_id": route.harness_id,
            "model_id": route.model_id,
            "quality_score": summary.average_quality_score,
            "latency_seconds": summary.average_duration_ms / 1000.0,
            "estimated_cost": summary.cost_per_successful_task_usd,
            "local": route.execution_mode == "local",
            "evidence": {
                "paired_sample_count": paired_count,
                "sample_count": summary.sample_count,
                "run_ids": sorted(item.run_id for item in samples if item.variant == variant),
                "decision_id": decision.decision_id,
            },
        }
    return EvaluationRoutingFeedback(
        variant=variant,
        harness_id=route.harness_id,
        model_id=route.model_id,
        eligible_for_operator_review=not reasons,
        reasons=tuple(reasons),
        sample_count=summary.sample_count,
        paired_sample_count=paired_count,
        success_rate=summary.task_success_rate,
        quality_score=summary.average_quality_score,
        average_duration_ms=summary.average_duration_ms,
        cost_per_successful_task_usd=summary.cost_per_successful_task_usd,
        evidence_run_ids=tuple(sorted(item.run_id for item in samples if item.variant == variant)),
        candidate_profile=profile,
    )
