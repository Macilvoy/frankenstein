from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from math import fsum, isfinite
from typing import Iterable


_OUTCOMES = frozenset({"succeeded", "failed", "partial", "cancelled"})
_EXECUTION_MODES = frozenset({"local", "cloud", "mixed", "unknown"})
_DIFFICULTIES = frozenset({"simple", "moderate", "complex", "unknown"})


def _identifier(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string.")
    if value != value.strip() or any(
        unicodedata.category(char) in {"Cc", "Cf"} for char in value
    ):
        raise ValueError(
            f"{name} must be trimmed and contain no control or format characters."
        )


def _optional_identifier(value: str | None, name: str) -> None:
    if value is not None:
        _identifier(value, name)


def _count(value: int | None, name: str) -> None:
    if value is not None and (
        isinstance(value, bool) or not isinstance(value, int) or value < 0
    ):
        raise ValueError(f"{name} must be a non-negative integer or None.")


def _measurement(value: float | None, name: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        raise ValueError(f"{name} must be finite, non-negative, or None.")
    try:
        finite = isfinite(value)
    except OverflowError:
        finite = False
    if not finite:
        raise ValueError(f"{name} must be finite, non-negative, or None.")


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return fsum(values) / len(values)


def _aware_datetime(value: datetime, name: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime.")


@dataclass(frozen=True, slots=True)
class EvaluationWorkload:
    """Versioned, privacy-classified description of a repeatable evaluation task.

    The contract intentionally stores task metadata and acceptance criteria, not
    raw project context, prompts, credentials, or generated output.
    """

    workload_id: str
    category: str
    expected_outcome: str
    acceptance_criteria: tuple[str, ...]
    evaluation_method: str
    privacy_classification: str
    dataset_version: str
    difficulty: str = "unknown"
    environment_constraints: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "workload_id", "category", "expected_outcome", "evaluation_method",
            "privacy_classification", "dataset_version",
        ):
            _identifier(getattr(self, name), name)
        if not isinstance(self.difficulty, str) or self.difficulty not in _DIFFICULTIES:
            raise ValueError("difficulty must be simple, moderate, complex, or unknown.")
        if not isinstance(self.acceptance_criteria, tuple) or not self.acceptance_criteria:
            raise ValueError("acceptance_criteria must be a non-empty tuple.")
        if not isinstance(self.environment_constraints, tuple):
            raise ValueError("environment_constraints must be a tuple.")
        for index, criterion in enumerate(self.acceptance_criteria):
            _identifier(criterion, f"acceptance_criteria[{index}]")
        if len(set(self.acceptance_criteria)) != len(self.acceptance_criteria):
            raise ValueError("acceptance_criteria must not contain duplicates.")
        for index, constraint in enumerate(self.environment_constraints):
            _identifier(constraint, f"environment_constraints[{index}]")


@dataclass(frozen=True, slots=True)
class TaskEvaluationMetrics:
    """One measured execution outcome; unavailable measurements stay None."""

    task_id: str
    run_id: str
    workload_id: str
    dataset_version: str
    variant: str
    outcome: str
    measured_at: datetime
    execution_mode: str
    model_id: str | None = None
    harness_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    duration_ms: float | None = None
    time_to_first_token_ms: float | None = None
    context_preparation_ms: float | None = None
    validation_ms: float | None = None
    estimated_cost_usd: float | None = None
    cpu_time_ms: float | None = None
    peak_memory_bytes: int | None = None
    peak_gpu_memory_bytes: int | None = None
    tool_invocations: int | None = None
    retries: int | None = None
    rework_count: int | None = None
    approval_requests: int | None = None
    user_interventions: int | None = None
    acceptance_criteria_total: int | None = None
    acceptance_criteria_passed: int | None = None
    quality_score: float | None = None
    failure_category: str | None = None
    quality_evaluator_id: str | None = None
    quality_evidence_references: tuple[str, ...] = ()
    quality_assessed_at: datetime | None = None

    def __post_init__(self) -> None:
        for name in ("task_id", "run_id", "workload_id", "dataset_version", "variant"):
            _identifier(getattr(self, name), name)
        _optional_identifier(self.model_id, "model_id")
        _optional_identifier(self.harness_id, "harness_id")
        _optional_identifier(self.failure_category, "failure_category")
        _optional_identifier(self.quality_evaluator_id, "quality_evaluator_id")
        _aware_datetime(self.measured_at, "measured_at")
        if not isinstance(self.quality_evidence_references, tuple):
            raise TypeError("quality_evidence_references must be a tuple.")
        for index, reference in enumerate(self.quality_evidence_references):
            _identifier(reference, f"quality_evidence_references[{index}]")
        if len(set(self.quality_evidence_references)) != len(self.quality_evidence_references):
            raise ValueError("quality_evidence_references must not contain duplicates.")
        if self.quality_assessed_at is not None:
            _aware_datetime(self.quality_assessed_at, "quality_assessed_at")
        if (self.quality_evaluator_id is None) != (self.quality_assessed_at is None):
            raise ValueError("quality evaluator identity and assessment timestamp must be supplied together.")
        if not isinstance(self.outcome, str) or self.outcome not in _OUTCOMES:
            raise ValueError(f"outcome must be one of {sorted(_OUTCOMES)}.")
        if (
            not isinstance(self.execution_mode, str)
            or self.execution_mode not in _EXECUTION_MODES
        ):
            raise ValueError(f"execution_mode must be one of {sorted(_EXECUTION_MODES)}.")

        for name in (
            "input_tokens", "output_tokens", "peak_memory_bytes",
            "peak_gpu_memory_bytes", "tool_invocations", "retries",
            "rework_count", "approval_requests", "user_interventions",
            "acceptance_criteria_total", "acceptance_criteria_passed",
        ):
            _count(getattr(self, name), name)
        for name in (
            "duration_ms", "time_to_first_token_ms", "context_preparation_ms",
            "validation_ms", "estimated_cost_usd", "cpu_time_ms",
        ):
            _measurement(getattr(self, name), name)

        if self.quality_score is not None:
            _measurement(self.quality_score, "quality_score")
            if self.quality_score > 1:
                raise ValueError("quality_score must be between 0 and 1.")
        if (self.acceptance_criteria_total is None) != (
            self.acceptance_criteria_passed is None
        ):
            raise ValueError(
                "acceptance_criteria_total and acceptance_criteria_passed must be supplied together."
            )
        if (
            self.acceptance_criteria_total is not None
            and self.acceptance_criteria_passed is not None
            and self.acceptance_criteria_passed > self.acceptance_criteria_total
        ):
            raise ValueError("acceptance_criteria_passed cannot exceed the total.")
        if (
            self.duration_ms is not None
            and self.time_to_first_token_ms is not None
            and self.time_to_first_token_ms > self.duration_ms
        ):
            raise ValueError("time_to_first_token_ms cannot exceed duration_ms.")
        if self.outcome == "failed" and not self.failure_category:
            raise ValueError("failed outcomes require a failure_category.")
        if self.outcome != "failed" and self.failure_category is not None:
            raise ValueError("failure_category is only valid for failed outcomes.")

    @property
    def total_tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


@dataclass(frozen=True, slots=True)
class WorkflowEvaluationSummary:
    """Aggregate that keeps failed-work resource consumption visible."""

    variant: str
    sample_count: int
    succeeded_count: int
    failed_count: int
    partial_count: int
    cancelled_count: int
    task_success_rate: float
    total_measured_tokens: int
    token_measurement_sample_count: int
    tokens_per_successful_task: float | None
    total_measured_cost_usd: float
    cost_measurement_sample_count: int
    cost_per_successful_task_usd: float | None
    average_duration_ms: float | None
    duration_measurement_sample_count: int
    average_quality_score: float | None
    quality_measurement_sample_count: int
    total_retries: int
    total_rework_count: int
    total_user_interventions: int
    execution_modes: tuple[str, ...]


def summarize_workflow_evaluations(
    samples: Iterable[TaskEvaluationMetrics],
    *,
    variant: str,
) -> WorkflowEvaluationSummary:
    """Aggregate one variant without dropping failed or partial executions."""
    _identifier(variant, "variant")
    selected = []
    for sample in samples:
        if not isinstance(sample, TaskEvaluationMetrics):
            raise TypeError("All samples must be TaskEvaluationMetrics instances.")
        if sample.variant == variant:
            selected.append(sample)
    if not selected:
        raise ValueError(f"No evaluation samples found for variant {variant!r}.")

    succeeded = sum(item.outcome == "succeeded" for item in selected)
    failed = sum(item.outcome == "failed" for item in selected)
    partial = sum(item.outcome == "partial" for item in selected)
    cancelled = sum(item.outcome == "cancelled" for item in selected)

    token_samples = [item.total_tokens for item in selected if item.total_tokens is not None]
    measured_token_components = sum(
        (item.input_tokens or 0) + (item.output_tokens or 0)
        for item in selected
    )
    cost_samples = [
        item.estimated_cost_usd for item in selected
        if item.estimated_cost_usd is not None
    ]
    duration_samples = [
        item.duration_ms for item in selected if item.duration_ms is not None
    ]
    quality_samples = [
        item.quality_score for item in selected if item.quality_score is not None
    ]

    total_tokens = measured_token_components
    try:
        total_cost = fsum(cost_samples)
    except OverflowError as exc:
        raise ValueError("Aggregate measured cost exceeds the supported numeric range.") from exc
    return WorkflowEvaluationSummary(
        variant=variant,
        sample_count=len(selected),
        succeeded_count=succeeded,
        failed_count=failed,
        partial_count=partial,
        cancelled_count=cancelled,
        task_success_rate=succeeded / len(selected),
        total_measured_tokens=total_tokens,
        token_measurement_sample_count=len(token_samples),
        tokens_per_successful_task=(
            total_tokens / succeeded
            if succeeded and len(token_samples) == len(selected)
            else None
        ),
        total_measured_cost_usd=total_cost,
        cost_measurement_sample_count=len(cost_samples),
        cost_per_successful_task_usd=(
            total_cost / succeeded
            if succeeded and len(cost_samples) == len(selected)
            else None
        ),
        average_duration_ms=(
            _mean(duration_samples)
        ),
        duration_measurement_sample_count=len(duration_samples),
        average_quality_score=(
            _mean(quality_samples)
        ),
        quality_measurement_sample_count=len(quality_samples),
        total_retries=sum(item.retries or 0 for item in selected),
        total_rework_count=sum(item.rework_count or 0 for item in selected),
        total_user_interventions=sum(item.user_interventions or 0 for item in selected),
        execution_modes=tuple(sorted({item.execution_mode for item in selected})),
    )


@dataclass(frozen=True, slots=True)
class EvaluationExperiment:
    """Reproducible, bounded experiment definition without private task content."""

    experiment_id: str
    objective: str
    hypothesis: str
    baseline_variant: str
    comparison_variants: tuple[str, ...]
    variant_fingerprints: tuple[tuple[str, str], ...]
    variable_under_test: str
    control_conditions: tuple[str, ...]
    workload_versions: tuple[tuple[str, str], ...]
    metric_names: tuple[str, ...]
    success_criteria: tuple[str, ...]
    regression_criteria: tuple[str, ...]
    max_runs: int
    rollback_strategy: str
    created_at: datetime
    max_cost_usd: float | None = None
    max_duration_ms: float | None = None
    fixture_fingerprints: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        for name in (
            "experiment_id", "objective", "hypothesis", "baseline_variant",
            "variable_under_test", "rollback_strategy",
        ):
            _identifier(getattr(self, name), name)
        _aware_datetime(self.created_at, "created_at")
        if not isinstance(self.comparison_variants, tuple) or not self.comparison_variants:
            raise ValueError("comparison_variants must be a non-empty tuple.")
        if not isinstance(self.variant_fingerprints, tuple) or not self.variant_fingerprints:
            raise ValueError("variant_fingerprints must be a non-empty tuple.")
        if not isinstance(self.control_conditions, tuple) or not self.control_conditions:
            raise ValueError("control_conditions must be a non-empty tuple.")
        if (
            not isinstance(self.workload_versions, tuple)
            or not self.workload_versions
        ):
            raise ValueError("workload_versions must be a non-empty tuple.")
        if not isinstance(self.metric_names, tuple) or not self.metric_names:
            raise ValueError("metric_names must be a non-empty tuple.")
        if not isinstance(self.success_criteria, tuple) or not self.success_criteria:
            raise ValueError("success_criteria must be a non-empty tuple.")
        if not isinstance(self.regression_criteria, tuple) or not self.regression_criteria:
            raise ValueError("regression_criteria must be a non-empty tuple.")
        for field_name, values in (
            ("comparison_variants", self.comparison_variants),
            ("control_conditions", self.control_conditions),
            ("metric_names", self.metric_names),
            ("success_criteria", self.success_criteria),
            ("regression_criteria", self.regression_criteria),
        ):
            for index, value in enumerate(values):
                _identifier(value, f"{field_name}[{index}]")
            if len(set(values)) != len(values):
                raise ValueError(f"{field_name} must not contain duplicates.")
        expected_variants = {self.baseline_variant, *self.comparison_variants}
        fingerprint_variants = set()
        for index, reference in enumerate(self.variant_fingerprints):
            if not isinstance(reference, tuple) or len(reference) != 2:
                raise ValueError(
                    f"variant_fingerprints[{index}] must be a (variant, sha256) tuple."
                )
            variant, fingerprint = reference
            _identifier(variant, f"variant_fingerprints[{index}].variant")
            if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
                raise ValueError(
                    f"variant_fingerprints[{index}].sha256 must be a lowercase SHA-256 hex digest."
                )
            if variant in fingerprint_variants:
                raise ValueError("variant_fingerprints must not repeat variants.")
            fingerprint_variants.add(variant)
        if fingerprint_variants != expected_variants:
            raise ValueError(
                "variant_fingerprints must cover the baseline and every comparison variant exactly."
            )
        if not isinstance(self.fixture_fingerprints, tuple) or len(self.fixture_fingerprints) > 10000:
            raise ValueError("fixture_fingerprints must be a tuple of at most 10000 entries.")
        fixture_ids = set()
        for index, reference in enumerate(self.fixture_fingerprints):
            if not isinstance(reference, tuple) or len(reference) != 2:
                raise ValueError(
                    f"fixture_fingerprints[{index}] must be a (fixture_id, sha256) tuple."
                )
            fixture_id, fingerprint = reference
            _identifier(fixture_id, f"fixture_fingerprints[{index}].fixture_id")
            if (
                not isinstance(fingerprint, str)
                or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None
            ):
                raise ValueError(
                    f"fixture_fingerprints[{index}].sha256 must be a lowercase SHA-256 digest."
                )
            if fixture_id in fixture_ids:
                raise ValueError("fixture_fingerprints must not repeat fixture IDs.")
            fixture_ids.add(fixture_id)
        normalized_workload_versions = []
        for index, reference in enumerate(self.workload_versions):
            if not isinstance(reference, tuple) or len(reference) != 2:
                raise ValueError(
                    f"workload_versions[{index}] must be a (workload_id, dataset_version) tuple."
                )
            _identifier(reference[0], f"workload_versions[{index}].workload_id")
            _identifier(reference[1], f"workload_versions[{index}].dataset_version")
            normalized_workload_versions.append(reference)
        if len(set(normalized_workload_versions)) != len(normalized_workload_versions):
            raise ValueError("workload_versions must not contain duplicates.")
        if self.baseline_variant in self.comparison_variants:
            raise ValueError("baseline_variant cannot also be a comparison variant.")
        if (
            isinstance(self.max_runs, bool)
            or not isinstance(self.max_runs, int)
            or not 1 <= self.max_runs <= 100000
        ):
            raise ValueError("max_runs must be an integer between 1 and 100000.")
        _measurement(self.max_cost_usd, "max_cost_usd")
        _measurement(self.max_duration_ms, "max_duration_ms")


@dataclass(frozen=True, slots=True)
class WorkflowEvaluationComparison:
    """Paired baseline comparison; deltas are comparison minus baseline."""

    baseline: WorkflowEvaluationSummary
    comparison: WorkflowEvaluationSummary
    paired_sample_count: int
    unmatched_baseline_sample_count: int
    unmatched_comparison_sample_count: int
    all_samples_paired: bool
    quality_comparable: bool
    task_success_rate_delta: float | None
    quality_score_delta: float | None
    average_tokens_per_run_delta: float | None
    average_duration_per_run_delta: float | None
    average_cost_per_run_delta: float | None
    task_success_paired_count: int
    quality_score_paired_count: int
    token_paired_count: int
    duration_paired_count: int
    cost_paired_count: int


def compare_workflow_evaluation_variants(
    samples: Iterable[TaskEvaluationMetrics],
    *,
    baseline_variant: str = "baseline",
    comparison_variant: str = "comparison",
) -> WorkflowEvaluationComparison:
    """Compare controlled variants only on uniquely paired workload/task runs."""
    _identifier(baseline_variant, "baseline_variant")
    _identifier(comparison_variant, "comparison_variant")
    if baseline_variant == comparison_variant:
        raise ValueError("Baseline and comparison variants must be different.")

    materialized = tuple(samples)
    baseline = summarize_workflow_evaluations(
        materialized, variant=baseline_variant
    )
    comparison = summarize_workflow_evaluations(
        materialized, variant=comparison_variant
    )
    baseline_items = [item for item in materialized if item.variant == baseline_variant]
    comparison_items = [
        item for item in materialized if item.variant == comparison_variant
    ]

    from collections import Counter

    def key(item: TaskEvaluationMetrics) -> tuple[str, str, str]:
        return item.workload_id, item.dataset_version, item.task_id

    baseline_counts = Counter(key(item) for item in baseline_items)
    comparison_counts = Counter(key(item) for item in comparison_items)
    paired_keys = {
        item_key
        for item_key in baseline_counts.keys() & comparison_counts.keys()
        if baseline_counts[item_key] == 1 and comparison_counts[item_key] == 1
    }
    baseline_by_key = {
        key(item): item for item in baseline_items if key(item) in paired_keys
    }
    comparison_by_key = {
        key(item): item for item in comparison_items if key(item) in paired_keys
    }
    paired_count = len(paired_keys)
    unmatched_baseline = len(baseline_items) - paired_count
    unmatched_comparison = len(comparison_items) - paired_count

    def metric_delta(
        getter,
    ) -> tuple[int, float | None]:
        deltas = []
        for item_key in sorted(paired_keys):
            old_value = getter(baseline_by_key[item_key])
            new_value = getter(comparison_by_key[item_key])
            if old_value is not None and new_value is not None:
                deltas.append(float(new_value) - float(old_value))
        return len(deltas), _mean(deltas)

    def success(item: TaskEvaluationMetrics) -> float:
        return float(item.outcome == "succeeded")

    success_count, success_delta = metric_delta(success)
    quality_count, quality_delta = metric_delta(lambda item: item.quality_score)
    token_count, token_delta = metric_delta(lambda item: item.total_tokens)
    duration_count, duration_delta = metric_delta(lambda item: item.duration_ms)
    cost_count, cost_delta = metric_delta(lambda item: item.estimated_cost_usd)

    return WorkflowEvaluationComparison(
        baseline=baseline,
        comparison=comparison,
        paired_sample_count=paired_count,
        unmatched_baseline_sample_count=unmatched_baseline,
        unmatched_comparison_sample_count=unmatched_comparison,
        all_samples_paired=(
            unmatched_baseline == 0
            and unmatched_comparison == 0
            and len(baseline_items) == len(comparison_items)
        ),
        quality_comparable=(
            unmatched_baseline == 0
            and unmatched_comparison == 0
            and len(baseline_items) == len(comparison_items)
            and quality_count == paired_count
        ),
        task_success_rate_delta=success_delta,
        quality_score_delta=quality_delta,
        average_tokens_per_run_delta=token_delta,
        average_duration_per_run_delta=duration_delta,
        average_cost_per_run_delta=cost_delta,
        task_success_paired_count=success_count,
        quality_score_paired_count=quality_count,
        token_paired_count=token_count,
        duration_paired_count=duration_count,
        cost_paired_count=cost_count,
    )
