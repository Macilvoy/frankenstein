from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean
from typing import Iterable

from core.context.evaluation import ContextEvaluationSample


@dataclass(frozen=True)
class EvaluationSummary:
    """Aggregate outcomes and preparation costs for one context variant."""

    variant: str
    sample_count: int
    scored_sample_count: int
    task_success_rate: float | None
    acceptance_criteria_pass_rate: float | None
    average_evaluator_score: float | None
    average_preparation_ms: float
    average_original_tokens: float
    average_final_tokens: float
    average_token_reduction_ratio: float | None
    average_compression_ms: float
    total_compression_tokens_saved: int
    total_cache_hits: int
    total_cache_misses: int
    required_provider_failure_samples: int
    average_requested_path_coverage: float | None
    requested_path_coverage_sample_count: int
    average_retrieved_file_count: float
    average_retrieved_bytes: float
    task_success_sample_count: int = 0
    acceptance_criteria_sample_count: int = 0


@dataclass(frozen=True)
class EvaluationComparison:
    """Baseline-versus-optimized deltas; positive quality deltas are better."""

    baseline: EvaluationSummary
    optimized: EvaluationSummary
    task_success_rate_delta: float | None
    acceptance_criteria_pass_rate_delta: float | None
    evaluator_score_delta: float | None
    preparation_ms_delta: float
    final_tokens_delta: float
    token_reduction_ratio_delta: float | None
    compression_ms_delta: float
    sample_count_delta: int
    paired_sample_count: int = 0
    unmatched_baseline_sample_count: int = 0
    unmatched_optimized_sample_count: int = 0
    quality_comparable: bool = False
    task_success_paired_sample_count: int = 0
    acceptance_criteria_paired_sample_count: int = 0
    evaluator_score_paired_sample_count: int = 0


def _mean(values: list[float]) -> float | None:
    return fmean(values) if values else None


def summarize_evaluations(
    samples: Iterable[ContextEvaluationSample],
    *,
    variant: str,
) -> EvaluationSummary:
    """Summarize samples belonging to one named context variant."""
    if not isinstance(variant, str) or not variant.strip():
        raise ValueError("variant must be a non-empty string.")

    selected = []
    for sample in samples:
        if not isinstance(sample, ContextEvaluationSample):
            raise TypeError("All samples must be ContextEvaluationSample instances.")
        if sample.variant == variant:
            selected.append(sample)

    if not selected:
        raise ValueError(f"No evaluation samples found for variant {variant!r}.")

    successes = [
        float(sample.feedback.task_success)
        for sample in selected
        if sample.feedback.task_success is not None
    ]
    acceptance = [
        float(sample.feedback.acceptance_criteria_passed)
        for sample in selected
        if sample.feedback.acceptance_criteria_passed is not None
    ]
    scores = [
        sample.feedback.evaluator_score
        for sample in selected
        if sample.feedback.evaluator_score is not None
    ]

    preparations = [sample.preparation for sample in selected]
    token_ratios = [
        (item.original_estimated_tokens - item.final_estimated_tokens)
        / item.original_estimated_tokens
        for item in preparations
        if item.original_estimated_tokens > 0
    ]

    retrieval_coverages = [
        item.retrieval_requested_paths_retrieved
        / item.retrieval_requested_path_count
        for item in preparations
        if item.retrieval_requested_path_count > 0
    ]

    return EvaluationSummary(
        variant=variant,
        sample_count=len(selected),
        scored_sample_count=len(scores),
        task_success_rate=_mean(successes),
        acceptance_criteria_pass_rate=_mean(acceptance),
        average_evaluator_score=_mean(scores),
        average_preparation_ms=fmean(item.preparation_ms for item in preparations),
        average_original_tokens=fmean(
            item.original_estimated_tokens for item in preparations
        ),
        average_final_tokens=fmean(
            item.final_estimated_tokens for item in preparations
        ),
        average_token_reduction_ratio=_mean(token_ratios),
        average_compression_ms=fmean(item.compression_ms for item in preparations),
        total_compression_tokens_saved=sum(
            item.compression_tokens_saved for item in preparations
        ),
        total_cache_hits=sum(item.cache_hits for item in preparations),
        total_cache_misses=sum(item.cache_misses for item in preparations),
        required_provider_failure_samples=sum(
            not item.required_providers_satisfied for item in preparations
        ),
        average_requested_path_coverage=_mean(retrieval_coverages),
        requested_path_coverage_sample_count=len(retrieval_coverages),
        average_retrieved_file_count=fmean(
            item.retrieval_file_count for item in preparations
        ),
        average_retrieved_bytes=fmean(
            item.retrieval_bytes for item in preparations
        ),
        task_success_sample_count=len(successes),
        acceptance_criteria_sample_count=len(acceptance),
    )


def compare_evaluation_variants(
    samples: Iterable[ContextEvaluationSample],
    *,
    baseline_variant: str = "baseline",
    optimized_variant: str = "optimized",
) -> EvaluationComparison:
    """Compare two variants using the same aggregate definitions."""
    if baseline_variant == optimized_variant:
        raise ValueError("Baseline and optimized variants must be different.")

    materialized = tuple(samples)
    baseline = summarize_evaluations(materialized, variant=baseline_variant)
    optimized = summarize_evaluations(materialized, variant=optimized_variant)

    def delta(new: float | None, old: float | None) -> float | None:
        if new is None or old is None:
            return None
        return new - old

    def sample_key(sample: ContextEvaluationSample) -> tuple:
        feedback = sample.feedback
        return (
            feedback.task_id,
            feedback.project_id,
            feedback.checkout_location_id,
        )

    baseline_samples = [
        sample for sample in materialized
        if sample.variant == baseline_variant
    ]
    optimized_samples = [
        sample for sample in materialized
        if sample.variant == optimized_variant
    ]

    from collections import Counter

    baseline_keys = Counter(map(sample_key, baseline_samples))
    optimized_keys = Counter(map(sample_key, optimized_samples))

    paired_keys = {
        key for key in baseline_keys.keys() & optimized_keys.keys()
        if baseline_keys[key] == 1 and optimized_keys[key] == 1
    }

    paired_count = len(paired_keys)
    unmatched_baseline = len(baseline_samples) - paired_count
    unmatched_optimized = len(optimized_samples) - paired_count

    quality_comparable = (
        unmatched_baseline == 0
        and unmatched_optimized == 0
        and len(baseline_samples) == len(optimized_samples)
    )

    baseline_by_key = {
        sample_key(sample): sample
        for sample in baseline_samples
        if baseline_keys[sample_key(sample)] == 1
        and optimized_keys[sample_key(sample)] == 1
    }
    optimized_by_key = {
        sample_key(sample): sample
        for sample in optimized_samples
        if baseline_keys[sample_key(sample)] == 1
        and optimized_keys[sample_key(sample)] == 1
    }

    def paired_metric_delta(attribute: str) -> tuple[int, float | None]:
        differences = []

        for key in paired_keys:
            old_value = getattr(
                baseline_by_key[key].feedback, attribute
            )
            new_value = getattr(
                optimized_by_key[key].feedback, attribute
            )

            if old_value is None or new_value is None:
                continue

            differences.append(float(new_value) - float(old_value))

        return len(differences), _mean(differences)

    task_pairs, task_delta = paired_metric_delta("task_success")
    acceptance_pairs, acceptance_delta = paired_metric_delta(
        "acceptance_criteria_passed"
    )
    score_pairs, score_delta = paired_metric_delta("evaluator_score")

    return EvaluationComparison(
        baseline=baseline,
        optimized=optimized,
        task_success_rate_delta=task_delta,
        acceptance_criteria_pass_rate_delta=acceptance_delta,
        evaluator_score_delta=score_delta,
        preparation_ms_delta=(
            optimized.average_preparation_ms - baseline.average_preparation_ms
        ),
        final_tokens_delta=(
            optimized.average_final_tokens - baseline.average_final_tokens
        ),
        token_reduction_ratio_delta=delta(
            optimized.average_token_reduction_ratio,
            baseline.average_token_reduction_ratio,
        ),
        compression_ms_delta=(
            optimized.average_compression_ms - baseline.average_compression_ms
        ),
        sample_count_delta=optimized.sample_count - baseline.sample_count,
        paired_sample_count=paired_count,
        unmatched_baseline_sample_count=unmatched_baseline,
        unmatched_optimized_sample_count=unmatched_optimized,
        quality_comparable=quality_comparable,
        task_success_paired_sample_count=task_pairs,
        acceptance_criteria_paired_sample_count=acceptance_pairs,
        evaluator_score_paired_sample_count=score_pairs,
    )
