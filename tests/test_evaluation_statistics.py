from datetime import datetime, timezone

import pytest

from core.evaluation.contracts import TaskEvaluationMetrics
from core.evaluation.statistics import paired_bootstrap_uncertainty


def _sample(variant, task_id, outcome, quality, cost):
    return TaskEvaluationMetrics(
        task_id=task_id,
        run_id=f"{variant}-{task_id}",
        workload_id="workload",
        dataset_version="v1",
        variant=variant,
        outcome=outcome,
        measured_at=datetime.now(timezone.utc),
        execution_mode="local",
        quality_score=quality,
        estimated_cost_usd=cost,
        duration_ms=100.0 if variant == "baseline" else 80.0,
        input_tokens=100,
        output_tokens=20,
    )


def test_paired_bootstrap_is_deterministic_and_reports_directional_uncertainty():
    samples = []
    for index in range(8):
        task = f"task-{index}"
        samples.append(_sample("baseline", task, "succeeded", 0.6, 0.10))
        samples.append(_sample("candidate", task, "succeeded", 0.8, 0.08))

    first = paired_bootstrap_uncertainty(
        samples, baseline_variant="baseline", comparison_variant="candidate",
        experiment_id="experiment", iterations=500,
    )
    second = paired_bootstrap_uncertainty(
        samples, baseline_variant="baseline", comparison_variant="candidate",
        experiment_id="experiment", iterations=500,
    )
    assert first == second
    assert first.paired_task_count == 8
    by_metric = {item.metric: item for item in first.intervals}
    assert by_metric["quality_score"].mean_delta == pytest.approx(0.2)
    assert by_metric["quality_score"].probability_improved == 1.0
    assert by_metric["cost_usd"].mean_delta < 0
    assert by_metric["cost_usd"].probability_improved == 1.0
    assert by_metric["duration_ms"].lower_bound == -20.0


def test_paired_bootstrap_keeps_incomplete_metrics_unknown():
    samples = [
        _sample("baseline", "task-1", "succeeded", None, None),
        _sample("candidate", "task-1", "succeeded", None, None),
    ]
    report = paired_bootstrap_uncertainty(
        samples, baseline_variant="baseline", comparison_variant="candidate",
        experiment_id="experiment", iterations=200,
    )
    by_metric = {item.metric: item for item in report.intervals}
    assert by_metric["quality_score"].paired_count == 0
    assert by_metric["quality_score"].mean_delta is None
    assert by_metric["cost_usd"].probability_improved is None
