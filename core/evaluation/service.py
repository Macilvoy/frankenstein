from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Callable, Iterable

from core.evaluation.contracts import (
    EvaluationExperiment,
    EvaluationWorkload,
    TaskEvaluationMetrics,
    WorkflowEvaluationComparison,
)
from core.evaluation.decision import (
    EvaluationDecision,
    EvaluationDecisionPolicy,
    evaluate_workflow_comparison,
)
from core.evaluation.quality import (
    AcceptanceCriterionResult,
    RuleBasedQualityEvaluator,
    apply_quality_assessment,
    create_human_quality_assessment,
)
from core.evaluation.runner import EvaluationExperimentResult, EvaluationExperimentRunner
from core.evaluation.store import EvaluationRecordConflict, PostgresEvaluationStore
from core.evaluation.statistics import EvaluationUncertaintyReport, paired_bootstrap_uncertainty


class NativeEvaluationUnresolvedError(RuntimeError):
    """Native dispatch or polling remains uncertain; preserve the running reservation."""


@dataclass(frozen=True, slots=True)
class EvaluationExecutionOutput:
    """Ephemeral executor output paired with its structured metric record."""

    metrics: TaskEvaluationMetrics
    execution_result: object

    def __post_init__(self) -> None:
        if not isinstance(self.metrics, TaskEvaluationMetrics):
            raise TypeError("metrics must be TaskEvaluationMetrics.")


EvaluationServiceExecutor = Callable[
    [EvaluationWorkload, str, str, str],
    TaskEvaluationMetrics | EvaluationExecutionOutput,
]


class EvaluationService:
    """Application boundary joining bounded execution, quality checks, and storage."""

    __slots__ = ("_store", "_executor", "_quality_evaluator", "_sealed")

    def __setattr__(self, name: str, value) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Evaluation service configuration is immutable.")
        object.__setattr__(self, name, value)

    def __init__(
        self,
        store: PostgresEvaluationStore,
        executor: EvaluationServiceExecutor,
        *,
        quality_evaluator: RuleBasedQualityEvaluator | None = None,
    ) -> None:
        if not isinstance(store, PostgresEvaluationStore):
            raise TypeError("A PostgresEvaluationStore is required.")
        if not callable(executor):
            raise TypeError("An evaluation executor callback is required.")
        if quality_evaluator is not None and not isinstance(
            quality_evaluator, RuleBasedQualityEvaluator
        ):
            raise TypeError("quality_evaluator must be a RuleBasedQualityEvaluator or None.")
        self._store = store
        self._executor = executor
        self._quality_evaluator = quality_evaluator
        self._sealed = True

    def create_experiment(self, experiment: EvaluationExperiment) -> EvaluationExperiment:
        return self._store.create_experiment(experiment)

    def get_experiment(self, experiment_id: str) -> EvaluationExperiment:
        return self._store.get_experiment(experiment_id)

    def list_experiments(self, *, limit: int = 100) -> tuple[EvaluationExperiment, ...]:
        return self._store.list_experiments(limit=limit)

    def run_experiment(
        self,
        experiment_id: str,
        workloads: Iterable[EvaluationWorkload],
        *,
        runs_per_workload: int = 1,
    ) -> EvaluationExperimentResult:
        experiment = self._store.get_experiment(experiment_id)
        validate_executor = getattr(self._executor, "validate_experiment", None)
        if experiment.fixture_fingerprints and not callable(validate_executor):
            raise ValueError("This experiment pins executable fixtures but the configured executor cannot validate them.")
        if callable(validate_executor):
            validate_executor(experiment)
        workload_snapshot = tuple(workloads)
        validate_workloads = getattr(self._executor, "validate_workloads", None)
        if callable(validate_workloads):
            validate_workloads(workload_snapshot)
        if (
            not isinstance(runs_per_workload, int)
            or isinstance(runs_per_workload, bool)
            or not 1 <= runs_per_workload <= 100
        ):
            raise ValueError("runs_per_workload must be an integer from 1 to 100.")
        planned = (
            len(workload_snapshot)
            * (1 + len(experiment.comparison_variants))
            * runs_per_workload
        )
        existing_runs = self._store.list_runs(experiment_id, limit=100000)
        if any(item["state"] == "running" for item in existing_runs):
            raise EvaluationRecordConflict(
                "An earlier evaluation run is still marked running. Inspect its native attempt and reconcile it only after confirming the native process is no longer active."
            )
        if len(existing_runs) + planned > experiment.max_runs:
            raise EvaluationRecordConflict(
                "The remaining experiment max_runs budget is insufficient."
            )

        def execute_and_persist(
            workload: EvaluationWorkload,
            variant: str,
            task_id: str,
            run_id: str,
        ) -> TaskEvaluationMetrics:
            self._store.begin_run(
                experiment_id,
                run_id=run_id,
                task_id=task_id,
                workload_id=workload.workload_id,
                dataset_version=workload.dataset_version,
                variant=variant,
            )
            try:
                execution = self._executor(workload, variant, task_id, run_id)
                if isinstance(execution, EvaluationExecutionOutput):
                    sample = execution.metrics
                    if self._quality_evaluator is not None:
                        assessment = self._quality_evaluator.evaluate(
                            workload, sample, execution.execution_result,
                        )
                        sample = apply_quality_assessment(sample, workload, assessment)
                else:
                    sample = execution
                    if self._quality_evaluator is not None:
                        raise ValueError(
                            "A configured quality evaluator requires ephemeral execution output."
                        )
                if not isinstance(sample, TaskEvaluationMetrics) or (
                    sample.task_id != task_id
                    or sample.run_id != run_id
                    or sample.workload_id != workload.workload_id
                    or sample.dataset_version != workload.dataset_version
                    or sample.variant != variant
                ):
                    raise ValueError(
                        "The executor returned metrics for a different scheduled run."
                    )
                return self._store.complete_run(experiment_id, sample)
            except NativeEvaluationUnresolvedError:
                # The native process may still be active. Keep the reservation
                # running so a subsequent invocation cannot duplicate dispatch.
                raise
            except TimeoutError:
                # The executor reached its explicit wall-clock budget and
                # cancelled native work; preserve that actionable cause.
                self._store.fail_run(
                    experiment_id, run_id, failure_category="execution_timeout",
                )
                raise
            except BaseException:
                self._store.fail_run(
                    experiment_id, run_id, failure_category="executor_or_evaluation_error",
                )
                raise

        return EvaluationExperimentRunner(execute_and_persist).run(
            experiment, workload_snapshot, runs_per_workload=runs_per_workload,
        )

    def compare(
        self,
        experiment_id: str,
        *,
        comparison_variant: str | None = None,
        quality_source: str = "deterministic",
    ) -> WorkflowEvaluationComparison:
        return self._store.compare_variants(
            experiment_id, comparison_variant=comparison_variant,
            quality_source=quality_source,
        )

    def record_human_review(
        self,
        experiment_id: str,
        workload: EvaluationWorkload,
        sample: TaskEvaluationMetrics,
        *,
        reviewer_id: str,
        criteria: tuple[AcceptanceCriterionResult, ...],
    ) -> str:
        """Capture append-only human assessment evidence for a completed run."""
        experiment = self._store.get_experiment(experiment_id)
        if (workload.workload_id, workload.dataset_version) not in set(experiment.workload_versions):
            raise ValueError("The reviewed workload version is not pinned by the experiment.")
        assessment = create_human_quality_assessment(
            workload, sample, reviewer_id=reviewer_id, criteria=criteria,
        )
        return self._store.record_quality_review(experiment_id, workload, assessment)

    def uncertainty(
        self,
        experiment_id: str,
        *,
        comparison_variant: str | None = None,
        iterations: int = 5000,
        confidence_level: float = 0.95,
        quality_source: str = "deterministic",
    ) -> EvaluationUncertaintyReport:
        experiment = self._store.get_experiment(experiment_id)
        selected_variant = comparison_variant or experiment.comparison_variants[0]
        samples = self._store.list_samples(
            experiment_id, limit=100000, quality_source=quality_source,
        )
        return paired_bootstrap_uncertainty(
            samples,
            baseline_variant=experiment.baseline_variant,
            comparison_variant=selected_variant,
            experiment_id=experiment_id,
            iterations=iterations,
            confidence_level=confidence_level,
        )

    def evaluate(
        self,
        experiment_id: str,
        *,
        comparison_variant: str | None = None,
        policy: EvaluationDecisionPolicy = EvaluationDecisionPolicy(),
        quality_source: str = "deterministic",
    ) -> EvaluationDecision:
        experiment = self._store.get_experiment(experiment_id)
        selected_variant = comparison_variant or experiment.comparison_variants[0]
        snapshot_marker = self._store.get_snapshot_marker(experiment_id)
        if snapshot_marker[1] != 0:
            raise EvaluationRecordConflict("An evaluation run is active; wait for all runs to reach a terminal state.")
        comparison = self._store.compare_variants(
            experiment_id, comparison_variant=selected_variant,
            quality_source=quality_source,
        )
        decision = evaluate_workflow_comparison(comparison, policy)
        decision_id = self._store.record_decision(
            experiment_id,
            comparison_variant=selected_variant,
            decision=decision,
            policy=policy,
            snapshot_marker=snapshot_marker,
            quality_source=quality_source,
        )
        return replace(decision, decision_id=decision_id)

    def promote(
        self,
        experiment_id: str,
        *,
        decision_id: str,
        variant: str,
        previous_fingerprint: str | None = None,
    ) -> str:
        experiment = self._store.get_experiment(experiment_id)
        fingerprints = dict(experiment.variant_fingerprints)
        if variant not in fingerprints:
            raise ValueError("variant is not pinned by the experiment.")
        return self._store.promote_variant(
            experiment_id,
            decision_id=decision_id,
            variant=variant,
            target_fingerprint=fingerprints[variant],
            previous_fingerprint=previous_fingerprint,
        )

    def rollback(
        self,
        experiment_id: str,
        promotion_id: str,
        *,
        reason: str,
    ) -> bool:
        return self._store.rollback_promotion(
            experiment_id, promotion_id, reason=reason,
        )
