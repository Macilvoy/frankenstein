from __future__ import annotations

from dataclasses import dataclass
from math import isfinite

from core.evaluation.contracts import WorkflowEvaluationComparison


@dataclass(frozen=True, slots=True)
class EvaluationDecisionPolicy:
    """Explicit conservative thresholds for evaluating a paired experiment."""

    min_paired_samples: int = 3
    max_success_rate_regression: float = 0.0
    max_quality_regression: float = 0.0
    max_cost_increase_ratio: float | None = 0.05
    max_duration_increase_ratio: float | None = 0.10
    min_success_rate_improvement: float = 0.01
    min_quality_improvement: float = 0.01
    min_cost_reduction_ratio: float = 0.01
    min_duration_reduction_ratio: float = 0.01
    require_improvement: bool = True

    def __post_init__(self) -> None:
        if (
            isinstance(self.min_paired_samples, bool)
            or not isinstance(self.min_paired_samples, int)
            or not 1 <= self.min_paired_samples <= 100000
        ):
            raise ValueError("min_paired_samples must be between 1 and 100000.")
        for name in (
            "max_success_rate_regression", "max_quality_regression",
            "min_success_rate_improvement", "min_quality_improvement", "min_cost_reduction_ratio",
            "min_duration_reduction_ratio",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not _is_finite(value) or value < 0:
                raise ValueError(f"{name} must be a finite non-negative number.")
        for name in ("max_cost_increase_ratio", "max_duration_increase_ratio"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
                or not _is_finite(value) or value < 0
            ):
                raise ValueError(f"{name} must be a finite non-negative number or None.")
        if self.max_success_rate_regression > 1 or self.max_quality_regression > 1:
            raise ValueError("Rate and quality regression thresholds cannot exceed 1.")
        if self.min_success_rate_improvement > 1 or self.min_quality_improvement > 1:
            raise ValueError("Success-rate and quality improvement thresholds cannot exceed 1.")
        if not isinstance(self.require_improvement, bool):
            raise TypeError("require_improvement must be a boolean.")


@dataclass(frozen=True, slots=True)
class EvaluationDecision:
    status: str
    paired_sample_count: int
    reasons: tuple[str, ...]
    decision_id: str | None = None

    def __post_init__(self) -> None:
        if self.status not in {"accepted", "rejected", "no_improvement", "insufficient_data"}:
            raise ValueError("Invalid evaluation decision status.")
        if isinstance(self.paired_sample_count, bool) or not isinstance(self.paired_sample_count, int) or self.paired_sample_count < 0:
            raise ValueError("paired_sample_count must be a non-negative integer.")
        if not isinstance(self.reasons, tuple) or not self.reasons or any(
            not isinstance(item, str) or not item.strip() for item in self.reasons
        ):
            raise ValueError("An evaluation decision requires explanatory reasons.")
        if self.decision_id is not None and (
            not isinstance(self.decision_id, str)
            or not __import__("re").fullmatch(r"decision-[0-9a-f]{32}", self.decision_id)
        ):
            raise ValueError("decision_id must be a valid persisted decision identifier or None.")


def _is_finite(value: int | float) -> bool:
    try:
        return isfinite(value)
    except OverflowError:
        return False


def _relative_change(baseline: float, candidate: float) -> float:
    if baseline == 0:
        return 0.0 if candidate == 0 else float("inf")
    return (candidate - baseline) / baseline


def evaluate_workflow_comparison(
    comparison: WorkflowEvaluationComparison,
    policy: EvaluationDecisionPolicy = EvaluationDecisionPolicy(),
) -> EvaluationDecision:
    """Apply explicit gates; this records an evaluation decision, not promotion."""
    if not isinstance(comparison, WorkflowEvaluationComparison):
        raise TypeError("comparison must be a WorkflowEvaluationComparison.")
    if not isinstance(policy, EvaluationDecisionPolicy):
        raise TypeError("policy must be an EvaluationDecisionPolicy.")

    count = comparison.paired_sample_count
    missing = []
    if count < policy.min_paired_samples:
        missing.append("paired sample count is below the configured minimum")
    if not comparison.all_samples_paired:
        missing.append("baseline and comparison samples are not fully paired")
    if not comparison.quality_comparable:
        missing.append("quality scores are not complete across all paired samples")
    if comparison.task_success_rate_delta is None:
        missing.append("paired task-success measurements are incomplete")
    if comparison.quality_score_delta is None:
        missing.append("paired quality measurements are incomplete")

    baseline = comparison.baseline
    candidate = comparison.comparison
    cost_change = None
    duration_change = None

    if policy.max_cost_increase_ratio is not None:
        if (
            baseline.cost_measurement_sample_count != baseline.sample_count
            or candidate.cost_measurement_sample_count != candidate.sample_count
        ):
            missing.append("cost measurements do not cover every run")
        elif baseline.sample_count:
            baseline_cost = baseline.total_measured_cost_usd / baseline.sample_count
            candidate_cost = candidate.total_measured_cost_usd / candidate.sample_count
            cost_change = _relative_change(baseline_cost, candidate_cost)

    if policy.max_duration_increase_ratio is not None:
        if (
            baseline.duration_measurement_sample_count != baseline.sample_count
            or candidate.duration_measurement_sample_count != candidate.sample_count
            or baseline.average_duration_ms is None
            or candidate.average_duration_ms is None
        ):
            missing.append("duration measurements do not cover every run")
        else:
            duration_change = _relative_change(
                baseline.average_duration_ms, candidate.average_duration_ms,
            )

    if missing:
        return EvaluationDecision("insufficient_data", count, tuple(dict.fromkeys(missing)))

    regressions = []
    if comparison.task_success_rate_delta < -policy.max_success_rate_regression:
        regressions.append("task success regressed beyond the configured threshold")
    if comparison.quality_score_delta < -policy.max_quality_regression:
        regressions.append("quality regressed beyond the configured threshold")
    if cost_change is not None and cost_change > policy.max_cost_increase_ratio:
        regressions.append("average measured cost increased beyond the configured threshold")
    if duration_change is not None and duration_change > policy.max_duration_increase_ratio:
        regressions.append("average duration increased beyond the configured threshold")
    if regressions:
        return EvaluationDecision("rejected", count, tuple(regressions))

    improvements = []
    if comparison.quality_score_delta >= policy.min_quality_improvement:
        improvements.append("quality improvement met its configured threshold")
    if cost_change is not None and -cost_change >= policy.min_cost_reduction_ratio:
        improvements.append("cost reduction met its configured threshold")
    if duration_change is not None and -duration_change >= policy.min_duration_reduction_ratio:
        improvements.append("duration reduction met its configured threshold")
    if policy.require_improvement and not improvements:
        return EvaluationDecision(
            "no_improvement", count,
            ("No measured improvement met the configured promotion-evidence threshold.",),
        )
    reasons = tuple(improvements or ("All configured regression gates passed.",))
    return EvaluationDecision("accepted", count, reasons)
