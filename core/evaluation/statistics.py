from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
from math import fsum
import random
from collections import Counter
from typing import Callable, Iterable

from core.evaluation.contracts import TaskEvaluationMetrics


@dataclass(frozen=True, slots=True)
class PairedMetricInterval:
    metric: str
    paired_count: int
    mean_delta: float | None
    lower_bound: float | None
    upper_bound: float | None
    probability_improved: float | None
    confidence_level: float
    improvement_direction: str


@dataclass(frozen=True, slots=True)
class EvaluationUncertaintyReport:
    baseline_variant: str
    comparison_variant: str
    paired_task_count: int
    unmatched_baseline_count: int
    unmatched_comparison_count: int
    bootstrap_iterations: int
    intervals: tuple[PairedMetricInterval, ...]


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] * (1.0 - weight) + ordered[upper] * weight


def paired_bootstrap_uncertainty(
    samples: Iterable[TaskEvaluationMetrics],
    *,
    baseline_variant: str,
    comparison_variant: str,
    experiment_id: str,
    iterations: int = 5000,
    confidence_level: float = 0.95,
) -> EvaluationUncertaintyReport:
    """Deterministic paired bootstrap intervals; descriptive, not causal proof."""
    if not isinstance(experiment_id, str) or not experiment_id.strip():
        raise ValueError("experiment_id must be a non-empty string.")
    if (
        isinstance(iterations, bool) or not isinstance(iterations, int)
        or not 200 <= iterations <= 20000
    ):
        raise ValueError("iterations must be between 200 and 20000.")
    if (
        isinstance(confidence_level, bool) or not isinstance(confidence_level, (int, float))
        or not 0.5 < confidence_level < 1.0
    ):
        raise ValueError("confidence_level must be between 0.5 and 1.0.")
    if (
        not isinstance(baseline_variant, str) or not baseline_variant.strip()
        or not isinstance(comparison_variant, str) or not comparison_variant.strip()
        or baseline_variant == comparison_variant
    ):
        raise ValueError("Distinct non-empty baseline and comparison variants are required.")

    materialized = tuple(samples)
    if any(not isinstance(sample, TaskEvaluationMetrics) for sample in materialized):
        raise TypeError("All samples must be TaskEvaluationMetrics.")
    baseline = [sample for sample in materialized if sample.variant == baseline_variant]
    candidate = [sample for sample in materialized if sample.variant == comparison_variant]

    def key(sample: TaskEvaluationMetrics) -> tuple[str, str, str]:
        return sample.workload_id, sample.dataset_version, sample.task_id

    baseline_counts = Counter(key(sample) for sample in baseline)
    candidate_counts = Counter(key(sample) for sample in candidate)
    paired_keys = sorted(
        item for item in baseline_counts.keys() & candidate_counts.keys()
        if baseline_counts[item] == 1 and candidate_counts[item] == 1
    )
    baseline_by_key = {key(sample): sample for sample in baseline if key(sample) in paired_keys}
    candidate_by_key = {key(sample): sample for sample in candidate if key(sample) in paired_keys}

    definitions: tuple[tuple[str, Callable[[TaskEvaluationMetrics], float | None], Callable[[TaskEvaluationMetrics], float | None], str], ...] = (
        ("task_success_rate", lambda item: float(item.outcome == "succeeded"), lambda item: float(item.outcome == "succeeded"), "higher"),
        ("quality_score", lambda item: item.quality_score, lambda item: item.quality_score, "higher"),
        ("cost_usd", lambda item: item.estimated_cost_usd, lambda item: item.estimated_cost_usd, "lower"),
        ("duration_ms", lambda item: item.duration_ms, lambda item: item.duration_ms, "lower"),
        ("tokens", lambda item: float(item.total_tokens) if item.total_tokens is not None else None, lambda item: float(item.total_tokens) if item.total_tokens is not None else None, "lower"),
    )
    intervals = []
    tail = (1.0 - float(confidence_level)) / 2.0
    for metric, baseline_getter, candidate_getter, direction in definitions:
        deltas = []
        for item_key in paired_keys:
            old = baseline_getter(baseline_by_key[item_key])
            new = candidate_getter(candidate_by_key[item_key])
            if old is not None and new is not None:
                deltas.append(float(new) - float(old))
        if not deltas:
            intervals.append(PairedMetricInterval(
                metric, 0, None, None, None, None, float(confidence_level), direction,
            ))
            continue
        seed_material = "|".join((experiment_id, baseline_variant, comparison_variant, metric, *map(str, paired_keys)))
        seed = int.from_bytes(sha256(seed_material.encode("utf-8")).digest()[:8], "big")
        generator = random.Random(seed)
        means = []
        improved = 0
        count = len(deltas)
        for _ in range(iterations):
            estimate = fsum(deltas[generator.randrange(count)] / count for _ in range(count))
            means.append(estimate)
            if (estimate > 0 if direction == "higher" else estimate < 0):
                improved += 1
        intervals.append(PairedMetricInterval(
            metric=metric,
            paired_count=count,
            mean_delta=fsum(value / count for value in deltas),
            lower_bound=_percentile(means, tail),
            upper_bound=_percentile(means, 1.0 - tail),
            probability_improved=improved / iterations,
            confidence_level=float(confidence_level),
            improvement_direction=direction,
        ))

    return EvaluationUncertaintyReport(
        baseline_variant=baseline_variant,
        comparison_variant=comparison_variant,
        paired_task_count=len(paired_keys),
        unmatched_baseline_count=len(baseline) - len(paired_keys),
        unmatched_comparison_count=len(candidate) - len(paired_keys),
        bootstrap_iterations=iterations,
        intervals=tuple(intervals),
    )
