from datetime import datetime, timezone
from dataclasses import replace

import pytest

from core.evaluation.contracts import EvaluationExperiment, EvaluationWorkload, TaskEvaluationMetrics
from core.evaluation.service import EvaluationExecutionOutput, EvaluationService
from core.evaluation.quality import RuleBasedQualityEvaluator
from core.evaluation.store import EvaluationRecordConflict, PostgresEvaluationStore


class _MemoryStore(PostgresEvaluationStore):
    def __init__(self, experiment, samples=()):
        self.experiment = experiment
        self.samples = list(samples)
        self.runs = {
            sample.run_id: {"state": "completed", "task_id": sample.task_id, "variant": sample.variant}
            for sample in self.samples
        }

    def list_runs(self, experiment_id, *, limit=1000):
        assert experiment_id == self.experiment.experiment_id
        return tuple(self.runs.values())[:limit]

    def begin_run(self, experiment_id, *, run_id, task_id, workload_id, dataset_version, variant):
        assert experiment_id == self.experiment.experiment_id
        self.runs[run_id] = {"state": "running", "task_id": task_id, "variant": variant}

    def complete_run(self, experiment_id, sample):
        assert self.runs[sample.run_id]["state"] == "running"
        self.runs[sample.run_id]["state"] = "completed"
        self.samples.append(sample)
        return sample

    def fail_run(self, experiment_id, run_id, *, failure_category):
        if self.runs.get(run_id, {}).get("state") != "running":
            return False
        self.runs[run_id]["state"] = "failed"
        self.runs[run_id]["failure_category"] = failure_category
        return True

    def get_experiment(self, experiment_id):
        assert experiment_id == self.experiment.experiment_id
        return self.experiment

    def list_samples(self, experiment_id, *, variant=None, limit=100000):
        return tuple(
            sample for sample in self.samples
            if variant is None or sample.variant == variant
        )

    def record_sample(self, experiment_id, sample):
        self.samples.append(sample)
        return sample

    def create_experiment(self, experiment):
        self.experiment = experiment
        return experiment


def _workload():
    return EvaluationWorkload(
        workload_id="workload-a",
        category="coding",
        expected_outcome="Reviewed result",
        acceptance_criteria=("Acceptance checks pass",),
        evaluation_method="automated_and_human_review",
        privacy_classification="local_metadata",
        dataset_version="v1",
    )


def _experiment(max_runs=2):
    return EvaluationExperiment(
        experiment_id="service-experiment",
        objective="Compare variants",
        hypothesis="Candidate is better",
        baseline_variant="baseline",
        comparison_variants=("candidate",),
        variant_fingerprints=(("baseline", "a" * 64), ("candidate", "b" * 64)),
        variable_under_test="context_strategy",
        control_conditions=("same workload",),
        workload_versions=(("workload-a", "v1"),),
        metric_names=("quality_score",),
        success_criteria=("quality improves",),
        regression_criteria=("success rate does not regress",),
        max_runs=max_runs,
        rollback_strategy="restore baseline",
        created_at=datetime.now(timezone.utc),
    )


def _sample(workload, variant, task_id, run_id):
    return TaskEvaluationMetrics(
        task_id=task_id, run_id=run_id,
        workload_id=workload.workload_id,
        dataset_version=workload.dataset_version,
        variant=variant, outcome="succeeded",
        measured_at=datetime.now(timezone.utc),
        execution_mode="local", quality_score=0.9,
    )


def test_evaluation_service_persists_each_completed_variant_run():
    store = _MemoryStore(_experiment())
    service = EvaluationService(
        store,
        lambda workload, variant, task_id, run_id: _sample(
            workload, variant, task_id, run_id,
        ),
    )
    result = service.run_experiment("service-experiment", (_workload(),))
    assert result.complete is True
    assert len(store.samples) == 2
    assert {sample.variant for sample in store.samples} == {"baseline", "candidate"}


def test_evaluation_service_checks_remaining_run_budget_before_execution():
    existing = _sample(_workload(), "baseline", "old-task", "old-run")
    store = _MemoryStore(_experiment(max_runs=2), (existing,))
    service = EvaluationService(
        store,
        lambda workload, variant, task_id, run_id: _sample(
            workload, variant, task_id, run_id,
        ),
    )
    with pytest.raises(EvaluationRecordConflict, match="remaining"):
        service.run_experiment("service-experiment", (_workload(),))
    assert len(store.samples) == 1


def test_evaluation_service_does_not_persist_mismatched_executor_identity():
    store = _MemoryStore(_experiment())
    service = EvaluationService(
        store,
        lambda workload, variant, task_id, run_id: _sample(
            workload, variant, "spoofed-task", run_id,
        ),
    )
    with pytest.raises(ValueError, match="different scheduled run"):
        service.run_experiment("service-experiment", (_workload(),))
    assert store.samples == []



def test_evaluation_service_applies_quality_checks_before_persisting_metrics():
    store = _MemoryStore(_experiment())
    workload = _workload()
    evaluator = RuleBasedQualityEvaluator(
        "acceptance-checks-v1",
        {"Acceptance checks pass": lambda workload, criterion, result: (True, "test:acceptance")},
    )

    def execute(workload, variant, task_id, run_id):
        return EvaluationExecutionOutput(
            _sample(workload, variant, task_id, run_id),
            execution_result={"ephemeral": "output"},
        )

    service = EvaluationService(store, execute, quality_evaluator=evaluator)
    result = service.run_experiment("service-experiment", (workload,))

    assert result.complete is True
    assert len(store.samples) == 2
    assert all(sample.acceptance_criteria_total == 1 for sample in store.samples)
    assert all(sample.acceptance_criteria_passed == 1 for sample in store.samples)
    assert all(sample.quality_score == 1.0 for sample in store.samples)
    assert all(sample.quality_evaluator_id == "acceptance-checks-v1" for sample in store.samples)
    assert all(sample.quality_evidence_references == ("test:acceptance",) for sample in store.samples)
    assert all(sample.quality_assessed_at is not None for sample in store.samples)



def test_evaluation_service_reserves_runs_and_records_executor_failures():
    store = _MemoryStore(_experiment())
    def fail(workload, variant, task_id, run_id):
        raise RuntimeError("sensitive executor detail")

    service = EvaluationService(store, fail)
    with pytest.raises(RuntimeError, match="sensitive executor detail"):
        service.run_experiment("service-experiment", (_workload(),))

    assert len(store.runs) == 1
    run = next(iter(store.runs.values()))
    assert run["state"] == "failed"
    assert run["failure_category"] == "executor_or_evaluation_error"
    assert store.samples == []



def test_service_rejects_fixture_pins_without_fixture_aware_executor():
    experiment = replace(
        _experiment(),
        fixture_fingerprints=(("fixture-a", "c" * 64),),
    )
    store = _MemoryStore(experiment)
    service = EvaluationService(store, lambda *args: None)
    with pytest.raises(ValueError, match="cannot validate"):
        service.run_experiment(experiment.experiment_id, (_workload(),))



def test_service_blocks_new_native_dispatch_while_prior_run_is_unresolved():
    experiment = _experiment(max_runs=20)
    store = _MemoryStore(experiment)
    store.runs["orphaned-run"] = {
        "state": "running", "task_id": "orphaned-task", "variant": "baseline",
    }
    calls = []
    service = EvaluationService(store, lambda *args: calls.append(args))
    with pytest.raises(EvaluationRecordConflict, match="still marked running"):
        service.run_experiment(experiment.experiment_id, (_workload(),))
    assert calls == []



def test_evaluation_service_records_execution_timeout_separately():
    store = _MemoryStore(_experiment())

    def timeout(workload, variant, task_id, run_id):
        raise TimeoutError("native execution exceeded its wall-clock budget")

    service = EvaluationService(store, timeout)
    with pytest.raises(TimeoutError, match="wall-clock budget"):
        service.run_experiment("service-experiment", (_workload(),))

    assert len(store.runs) == 1
    run = next(iter(store.runs.values()))
    assert run["state"] == "failed"
    assert run["failure_category"] == "execution_timeout"
    assert store.samples == []
