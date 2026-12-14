from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isfinite

from core.context.models import ContextResult

from core.context.contracts import CONTEXT_CONTRACT_VERSION


def _non_empty(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string.")


def _optional_non_empty(value: str | None, name: str) -> None:
    if value is not None:
        _non_empty(value, name)


def _non_negative(value: int | float, name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be numeric.")
    if not isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and non-negative.")


@dataclass(frozen=True)
class ContextPreparationMetrics:
    """Measured cost and output characteristics of one context preparation."""

    task_id: str
    project_id: str | None
    checkout_location_id: str | None
    execution_role: str | None
    preparation_ms: float
    item_count: int
    original_estimated_tokens: int
    final_estimated_tokens: int
    deduplicated_items: int
    omitted_items: int
    budget_exceeded: bool
    compressed_items: int
    rejected_compressions: int
    compression_attempted_items: int
    compression_tokens_saved: int
    compression_ms: float
    cache_entries: int
    cache_bytes: int
    cache_hits: int
    cache_misses: int
    cache_evictions: int
    required_providers_satisfied: bool
    required_provider_failure_count: int
    retrieval_requested_path_count: int
    retrieval_requested_paths_found: int
    retrieval_requested_paths_retrieved: int
    retrieval_file_count: int
    retrieval_bytes: int
    context_contract_version: int = CONTEXT_CONTRACT_VERSION
    measured_at: str = ""

    def __post_init__(self) -> None:
        _non_empty(self.task_id, "task_id")
        _optional_non_empty(self.project_id, "project_id")
        _optional_non_empty(self.checkout_location_id, "checkout_location_id")
        _optional_non_empty(self.execution_role, "execution_role")

        for name in (
            "preparation_ms", "compression_ms",
        ):
            _non_negative(getattr(self, name), name)

        for name in (
            "item_count", "original_estimated_tokens",
            "final_estimated_tokens", "deduplicated_items",
            "omitted_items", "compressed_items",
            "rejected_compressions", "compression_attempted_items",
            "compression_tokens_saved", "cache_entries", "cache_bytes",
            "cache_hits", "cache_misses", "cache_evictions",
            "required_provider_failure_count",
            "retrieval_requested_path_count",
            "retrieval_requested_paths_found",
            "retrieval_requested_paths_retrieved",
            "retrieval_file_count",
            "retrieval_bytes",
            "context_contract_version",
        ):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer.")

        if not isinstance(self.budget_exceeded, bool):
            raise ValueError("budget_exceeded must be boolean.")
        if not isinstance(self.required_providers_satisfied, bool):
            raise ValueError("required_providers_satisfied must be boolean.")
        if self.measured_at:
            try:
                datetime.fromisoformat(self.measured_at)
            except ValueError as exc:
                raise ValueError("measured_at must be an ISO 8601 timestamp.") from exc

    @classmethod
    def from_result(
        cls,
        result: ContextResult,
        *,
        preparation_ms: float,
    ) -> ContextPreparationMetrics:
        """Capture preparation metrics without modifying the context result."""
        if not isinstance(result, ContextResult):
            raise TypeError("result must be a ContextResult.")
        _non_negative(preparation_ms, "preparation_ms")

        optimization = result.optimization
        cache = result.cache_metrics
        failures = result.required_provider_failures

        return cls(
            task_id=result.task_id,
            project_id=result.project_id,
            checkout_location_id=result.checkout_location_id,
            execution_role=result.execution_role,
            preparation_ms=float(preparation_ms),
            item_count=len(result.items),
            original_estimated_tokens=optimization.original_estimated_tokens,
            final_estimated_tokens=optimization.final_estimated_tokens,
            deduplicated_items=optimization.deduplicated_items,
            omitted_items=optimization.omitted_items,
            budget_exceeded=optimization.budget_exceeded,
            compressed_items=optimization.compressed_items,
            rejected_compressions=optimization.rejected_compressions,
            compression_attempted_items=optimization.compression_attempted_items,
            compression_tokens_saved=optimization.compression_tokens_saved,
            compression_ms=optimization.compression_ms,
            cache_entries=cache.entries,
            cache_bytes=cache.bytes,
            cache_hits=cache.hits,
            cache_misses=cache.misses,
            cache_evictions=cache.evictions,
            required_providers_satisfied=result.required_providers_satisfied,
            required_provider_failure_count=len(failures),
            retrieval_requested_path_count=result.retrieval_metrics.requested_path_count,
            retrieval_requested_paths_found=result.retrieval_metrics.requested_paths_found,
            retrieval_requested_paths_retrieved=result.retrieval_metrics.requested_paths_retrieved,
            retrieval_file_count=result.retrieval_metrics.retrieved_file_count,
            retrieval_bytes=result.retrieval_metrics.retrieved_bytes,
            measured_at=datetime.now(timezone.utc).isoformat(),
        )


@dataclass(frozen=True)
class ContextExecutionFeedback:
    """Downstream task outcome supplied by an evaluator or orchestrator."""

    task_id: str
    project_id: str | None = None
    checkout_location_id: str | None = None
    task_success: bool | None = None
    acceptance_criteria_passed: bool | None = None
    evaluator_score: float | None = None
    evaluator_id: str | None = None
    evaluated_at: str = ""

    def __post_init__(self) -> None:
        _non_empty(self.task_id, "task_id")
        _optional_non_empty(self.project_id, "project_id")
        _optional_non_empty(self.checkout_location_id, "checkout_location_id")
        _optional_non_empty(self.evaluator_id, "evaluator_id")

        for name in ("task_success", "acceptance_criteria_passed"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, bool):
                raise ValueError(f"{name} must be boolean or None.")

        if self.evaluator_score is not None:
            _non_negative(self.evaluator_score, "evaluator_score")
            if self.evaluator_score > 1:
                raise ValueError("evaluator_score must be between 0 and 1.")

        if self.evaluated_at:
            try:
                datetime.fromisoformat(self.evaluated_at)
            except ValueError as exc:
                raise ValueError("evaluated_at must be an ISO 8601 timestamp.") from exc


@dataclass(frozen=True)
class ContextEvaluationSample:
    """A preparation measurement paired with its downstream outcome."""

    preparation: ContextPreparationMetrics
    feedback: ContextExecutionFeedback
    variant: str = "default"

    def __post_init__(self) -> None:
        if not isinstance(self.preparation, ContextPreparationMetrics):
            raise TypeError("preparation must be ContextPreparationMetrics.")
        if not isinstance(self.feedback, ContextExecutionFeedback):
            raise TypeError("feedback must be ContextExecutionFeedback.")
        _non_empty(self.variant, "variant")

        preparation = self.preparation
        feedback = self.feedback
        if preparation.task_id != feedback.task_id:
            raise ValueError("Preparation and feedback task IDs do not match.")
        if preparation.project_id != feedback.project_id:
            raise ValueError("Preparation and feedback project IDs do not match.")
        if preparation.checkout_location_id != feedback.checkout_location_id:
            raise ValueError("Preparation and feedback checkout IDs do not match.")
