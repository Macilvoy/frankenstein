from datetime import datetime, timezone

import pytest

from core.evaluation.contracts import (
    EvaluationExperiment,
    EvaluationWorkload,
    TaskEvaluationMetrics,
)
from core.evaluation.runner import EvaluationExperimentRunner


def _experiment(**overrides):
    values = {
        "experiment_id": "runner-smoke",
        "objective": "Compare two variants",
        "hypothesis": "The candidate improves quality",
        "baseline_variant": "baseline",
        "comparison_variants": ("candidate",),
        "variant_fingerprints": (("baseline", "a" * 64), ("candidate", "b" * 64)),
        "variable_under_test": "routing_policy",
        "control_conditions": ("same workload", "same model capability"),
        "workload_versions": (("workload-a", "v1"), ("workload-b", "v1")),
        "metric_names": ("quality_score", "duration_ms", "estimated_cost_usd"),
        "success_criteria": ("quality does not regress",),
        "regression_criteria": ("cost does not increase by more than 5 percent",),
        "max_runs": 8,
        "rollback_strategy": "restore baseline routing policy",
        "created_at": datetime.now(timezone.utc),
    }
    values.update(overrides)
    return EvaluationExperiment(**values)


def _workloads():
    return tuple(
        EvaluationWorkload(
            workload_id=f"workload-{letter}",
            category="coding",
            expected_outcome="Reviewed result",
            acceptance_criteria=("All acceptance checks pass",),
            evaluation_method="automated_and_human_review",
            privacy_classification="local_repository_metadata",
            dataset_version="v1",
        )
        for letter in ("a", "b")
    )


def _metrics(workload, variant, task_id, run_id, *, cost=0.01, duration=100.0):
    return TaskEvaluationMetrics(
        task_id=task_id,
        run_id=run_id,
        workload_id=workload.workload_id,
        dataset_version=workload.dataset_version,
        variant=variant,
        outcome="succeeded",
        measured_at=datetime.now(timezone.utc),
        execution_mode="local",
        duration_ms=duration,
        estimated_cost_usd=cost,
        quality_score=0.9 if variant == "baseline" else 0.95,
    )


def test_runner_executes_balanced_paired_schedule_and_compares_variants():
    calls = []

    def execute(workload, variant, task_id, run_id):
        calls.append((workload.workload_id, variant, task_id))
        return _metrics(workload, variant, task_id, run_id)

    result = EvaluationExperimentRunner(execute).run(_experiment(), _workloads())
    assert result.complete is True
    assert result.planned_run_count == result.completed_run_count == 4
    assert result.comparison is not None
    assert result.comparison.paired_sample_count == 2
    assert result.comparison.quality_comparable is True
    assert len({sample.run_id for sample in result.samples}) == 4
    assert len({task_id for _, _, task_id in calls}) == 2


def test_runner_stops_when_declared_cost_measurement_is_missing():
    calls = []

    def execute(workload, variant, task_id, run_id):
        calls.append(variant)
        cost = None if variant == "candidate" else 0.01
        return _metrics(workload, variant, task_id, run_id, cost=cost)

    result = EvaluationExperimentRunner(execute).run(
        _experiment(max_cost_usd=1.0), _workloads(),
    )
    assert result.complete is False
    assert result.stop_reason == "cost_measurement_incomplete"
    assert result.completed_run_count == 2
    assert calls == ["baseline", "candidate"]


def test_runner_rejects_unpinned_or_extra_workloads():
    runner = EvaluationExperimentRunner(
        lambda workload, variant, task_id, run_id: _metrics(
            workload, variant, task_id, run_id,
        )
    )
    with pytest.raises(ValueError, match="exactly match"):
        runner.run(_experiment(), _workloads()[:1])


def test_runner_rejects_schedule_that_exceeds_experiment_run_budget():
    runner = EvaluationExperimentRunner(
        lambda workload, variant, task_id, run_id: _metrics(
            workload, variant, task_id, run_id,
        )
    )
    with pytest.raises(ValueError, match="max_runs"):
        runner.run(_experiment(max_runs=3), _workloads())


def test_runner_rejects_executor_metrics_for_another_run():
    runner = EvaluationExperimentRunner(
        lambda workload, variant, task_id, run_id: _metrics(
            workload, variant, task_id, "wrong-run",
        )
    )
    with pytest.raises(ValueError, match="different scheduled run"):
        runner.run(_experiment(), _workloads())



def test_runner_returns_a_comparison_for_each_declared_variant():
    experiment = _experiment(
        comparison_variants=("candidate", "alternate"),
        variant_fingerprints=(
            ("baseline", "a" * 64),
            ("candidate", "b" * 64),
            ("alternate", "c" * 64),
        ),
        max_runs=12,
    )
    runner = EvaluationExperimentRunner(
        lambda workload, variant, task_id, run_id: _metrics(
            workload, variant, task_id, run_id,
        )
    )
    result = runner.run(experiment, _workloads())
    assert len(result.comparisons) == 2
    assert result.comparison is result.comparisons[0]
    assert {item.comparison.variant for item in result.comparisons} == {
        "candidate", "alternate",
    }


def test_runner_uses_distinct_pairing_task_ids_across_repeated_invocations():
    executor = lambda workload, variant, task_id, run_id: _metrics(
        workload, variant, task_id, run_id,
    )
    runner = EvaluationExperimentRunner(executor)
    first = runner.run(_experiment(), _workloads())
    second = runner.run(_experiment(), _workloads())
    first_ids = {item.task_id for item in first.samples}
    second_ids = {item.task_id for item in second.samples}
    assert len(first_ids) == len(second_ids) == 2
    assert first_ids.isdisjoint(second_ids)
    for result in (first, second):
        for task_id in {item.task_id for item in result.samples}:
            assert {
                item.variant for item in result.samples if item.task_id == task_id
            } == {"baseline", "candidate"}
