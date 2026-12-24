from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import fsum
from typing import Callable, Iterable
from uuid import uuid4

from core.evaluation.contracts import (
    EvaluationExperiment,
    EvaluationWorkload,
    TaskEvaluationMetrics,
    WorkflowEvaluationComparison,
    compare_workflow_evaluation_variants,
)


EvaluationExecutor = Callable[
    [EvaluationWorkload, str, str, str],
    TaskEvaluationMetrics,
]


@dataclass(frozen=True, slots=True)
class EvaluationExperimentResult:
    """One bounded runner invocation; samples are safe metadata, not raw outputs."""

    experiment_id: str
    samples: tuple[TaskEvaluationMetrics, ...]
    comparisons: tuple[WorkflowEvaluationComparison, ...]
    planned_run_count: int
    completed_run_count: int
    stop_reason: str | None
    started_at: datetime
    completed_at: datetime

    @property
    def comparison(self) -> WorkflowEvaluationComparison | None:
        """Backward-compatible first comparison, when one is available."""
        return self.comparisons[0] if self.comparisons else None

    @property
    def complete(self) -> bool:
        return self.stop_reason is None and self.completed_run_count == self.planned_run_count


@dataclass(frozen=True, slots=True, init=False)
class EvaluationExperimentRunner:
    """Execute a reproducible variant schedule through an injected task executor.

    The runner owns scheduling and budget checks, not task execution, routing,
    prompt construction, or quality judgments. The executor must return a
    validated TaskEvaluationMetrics record for every completed run. No retries
    are performed implicitly.
    """

    _executor: EvaluationExecutor

    def __init__(self, executor: EvaluationExecutor) -> None:
        if not callable(executor):
            raise TypeError("An evaluation executor callback is required.")
        object.__setattr__(self, "_executor", executor)

    def run(
        self,
        experiment: EvaluationExperiment,
        workloads: Iterable[EvaluationWorkload],
        *,
        runs_per_workload: int = 1,
    ) -> EvaluationExperimentResult:
        if not isinstance(experiment, EvaluationExperiment):
            raise TypeError("experiment must be an EvaluationExperiment.")
        if (
            isinstance(runs_per_workload, bool)
            or not isinstance(runs_per_workload, int)
            or not 1 <= runs_per_workload <= 100
        ):
            raise ValueError("runs_per_workload must be an integer from 1 to 100.")

        materialized = tuple(workloads)
        if any(not isinstance(item, EvaluationWorkload) for item in materialized):
            raise TypeError("All workloads must be EvaluationWorkload instances.")
        by_reference = {}
        for workload in materialized:
            reference = (workload.workload_id, workload.dataset_version)
            if reference in by_reference:
                raise ValueError("Workload references must be unique.")
            by_reference[reference] = workload

        expected_references = set(experiment.workload_versions)
        if set(by_reference) != expected_references:
            raise ValueError(
                "The supplied workload IDs and dataset versions must exactly match the experiment."
            )

        variants = (experiment.baseline_variant, *experiment.comparison_variants)
        planned = len(materialized) * len(variants) * runs_per_workload
        if planned > experiment.max_runs:
            raise ValueError(
                "The requested balanced schedule exceeds the experiment max_runs budget."
            )

        schedule = []
        # Each invocation gets its own pairing namespace. Variants within this
        # batch share task IDs; later invocations cannot collide with old pairs.
        batch_id = uuid4().hex[:12]
        for workload in sorted(materialized, key=lambda item: item.workload_id):
            for repetition in range(1, runs_per_workload + 1):
                task_id = f"{workload.workload_id}.rep-{repetition}.{batch_id}"
                for variant in variants:
                    schedule.append((workload, variant, task_id))

        started_at = datetime.now(timezone.utc)
        samples: list[TaskEvaluationMetrics] = []
        seen_run_ids: set[str] = set()
        stop_reason = None
        measured_costs: list[float] = []
        measured_durations: list[float] = []

        for workload, variant, task_id in schedule:
            if experiment.max_duration_ms is not None and sum(measured_durations) >= experiment.max_duration_ms:
                stop_reason = "duration_budget_exhausted"
                break
            if experiment.max_cost_usd is not None and sum(measured_costs) >= experiment.max_cost_usd:
                stop_reason = "cost_budget_exhausted"
                break

            run_id = f"run-{uuid4().hex}"
            sample = self._executor(workload, variant, task_id, run_id)
            if not isinstance(sample, TaskEvaluationMetrics):
                raise TypeError("The evaluation executor must return TaskEvaluationMetrics.")
            if (
                sample.task_id != task_id
                or sample.run_id != run_id
                or sample.workload_id != workload.workload_id
                or sample.dataset_version != workload.dataset_version
                or sample.variant != variant
            ):
                raise ValueError("The executor returned metrics for a different scheduled run.")
            if sample.run_id in seen_run_ids:
                raise ValueError("The executor returned a duplicate run identifier.")
            seen_run_ids.add(sample.run_id)
            samples.append(sample)

            if experiment.max_cost_usd is not None:
                if sample.estimated_cost_usd is None:
                    stop_reason = "cost_measurement_incomplete"
                    break
                measured_costs.append(float(sample.estimated_cost_usd))
                if fsum(measured_costs) > experiment.max_cost_usd:
                    stop_reason = "cost_budget_exceeded"
                    break

            if experiment.max_duration_ms is not None:
                if sample.duration_ms is None:
                    stop_reason = "duration_measurement_incomplete"
                    break
                measured_durations.append(float(sample.duration_ms))
                if fsum(measured_durations) > experiment.max_duration_ms:
                    stop_reason = "duration_budget_exceeded"
                    break

        comparisons = []
        if samples:
            for comparison_variant in experiment.comparison_variants:
                try:
                    comparisons.append(compare_workflow_evaluation_variants(
                        samples,
                        baseline_variant=experiment.baseline_variant,
                        comparison_variant=comparison_variant,
                    ))
                except ValueError:
                    # A budget stop can leave a variant without any completed run.
                    continue

        completed_at = datetime.now(timezone.utc)
        return EvaluationExperimentResult(
            experiment_id=experiment.experiment_id,
            samples=tuple(samples),
            comparisons=tuple(comparisons),
            planned_run_count=planned,
            completed_run_count=len(samples),
            stop_reason=stop_reason,
            started_at=started_at,
            completed_at=completed_at,
        )
