from __future__ import annotations

from typing import Iterable

from core.evaluation.contracts import EvaluationExperiment, EvaluationWorkload, TaskEvaluationMetrics
from core.evaluation.runner import EvaluationExperimentResult, EvaluationExperimentRunner, EvaluationExecutor
from core.evaluation.store import EvaluationRecordConflict, PostgresEvaluationStore
from core.evaluation.decision import EvaluationDecision, EvaluationDecisionPolicy, evaluate_workflow_comparison


class EvaluationService:
    """Application boundary joining bounded experiment execution to durable records."""

    __slots__ = ("_store", "_executor", "_sealed")

    def __setattr__(self, name: str, value) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("Evaluation service configuration is immutable.")
        object.__setattr__(self, name, value)

    def __init__(
        self,
        store: PostgresEvaluationStore,
        executor: EvaluationExecutor,
    ) -> None:
        if not isinstance(store, PostgresEvaluationStore):
            raise TypeError("A PostgresEvaluationStore is required.")
        if not callable(executor):
            raise TypeError("An evaluation executor callback is required.")
        self._store = store
        self._executor = executor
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
        workload_snapshot = tuple(workloads)
        if not isinstance(runs_per_workload, int) or isinstance(runs_per_workload, bool) or not 1 <= runs_per_workload <= 100:
            raise ValueError("runs_per_workload must be an integer from 1 to 100.")
        planned = (
            len(workload_snapshot)
            * (1 + len(experiment.comparison_variants))
            * runs_per_workload
        )
        existing = self._store.list_samples(experiment_id, limit=100000)
        if len(existing) + planned > experiment.max_runs:
            raise EvaluationRecordConflict("The remaining experiment max_runs budget is insufficient.")

        def execute_and_persist(
            workload: EvaluationWorkload,
            variant: str,
            task_id: str,
            run_id: str,
        ) -> TaskEvaluationMetrics:
            sample = self._executor(workload, variant, task_id, run_id)
            if not isinstance(sample, TaskEvaluationMetrics) or (\n                sample.task_id != task_id\n                or sample.run_id != run_id\n                or sample.workload_id != workload.workload_id\n                or sample.dataset_version != workload.dataset_version\n                or sample.variant != variant\n            ):\n                raise ValueError("The executor returned metrics for a different scheduled run.")\n            self._store.record_sample(experiment_id, sample)
            return sample

        return EvaluationExperimentRunner(execute_and_persist).run(
            experiment, workload_snapshot, runs_per_workload=runs_per_workload,
        )

    def compare(
        self,
        experiment_id: str,
        *,
        comparison_variant: str | None = None,
    ):
        return self._store.compare_variants(
            experiment_id, comparison_variant=comparison_variant,
        )


    def evaluate(
        self,
        experiment_id: str,
        *,
        comparison_variant: str | None = None,
        policy: EvaluationDecisionPolicy = EvaluationDecisionPolicy(),
    ) -> EvaluationDecision:
        comparison = self._store.compare_variants(
            experiment_id, comparison_variant=comparison_variant,
        )
        return evaluate_workflow_comparison(comparison, policy)
