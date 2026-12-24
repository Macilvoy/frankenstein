from datetime import datetime, timezone

import pytest

from core.evaluation import (
    EvaluationExperiment,
    EvaluationWorkload,
    TaskEvaluationMetrics,
    compare_workflow_evaluation_variants,
    summarize_workflow_evaluations,
)


def _sample(
    *,
    run_id: str = "run-1",
    outcome: str = "succeeded",
    variant: str = "baseline",
    input_tokens: int | None = 100,
    output_tokens: int | None = 50,
    cost: float | None = 0.01,
    failure_category: str | None = None,
    **overrides,
) -> TaskEvaluationMetrics:
    values = {
        "task_id": "task-1",
        "run_id": run_id,
        "workload_id": "repo-change-01",
        "dataset_version": "trendscope-v1",
        "variant": variant,
        "outcome": outcome,
        "measured_at": datetime.now(timezone.utc),
        "execution_mode": "local",
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated_cost_usd": cost,
        "duration_ms": 1200,
        "retries": 0,
        "rework_count": 0,
        "user_interventions": 0,
        "failure_category": failure_category,
    }
    values.update(overrides)
    return TaskEvaluationMetrics(**values)


def test_workload_requires_stable_metadata_and_acceptance_criteria():
    workload = EvaluationWorkload(
        workload_id="repo-change-01",
        category="coding",
        expected_outcome="A reviewed implementation",
        acceptance_criteria=("Focused tests pass", "No unrelated changes"),
        evaluation_method="automated-and-human-review",
        privacy_classification="private-project",
        dataset_version="trendscope-v1",
        difficulty="complex",
    )
    assert workload.workload_id == "repo-change-01"
    assert len(workload.acceptance_criteria) == 2


@pytest.mark.parametrize(
    "kwargs",
    [
        {"difficulty": "impossible"},
        {"acceptance_criteria": ()},
        {"acceptance_criteria": ("duplicate", "duplicate")},
        {"acceptance_criteria": ("valid", "bad\ncriterion")},
        {"environment_constraints": ["windows"]},
    ],
)
def test_workload_rejects_invalid_metadata(kwargs):
    values = {
        "workload_id": "repo-change-01",
        "category": "coding",
        "expected_outcome": "A reviewed implementation",
        "acceptance_criteria": ("Focused tests pass",),
        "evaluation_method": "automated",
        "privacy_classification": "private",
        "dataset_version": "v1",
    }
    values.update(kwargs)
    with pytest.raises(ValueError):
        EvaluationWorkload(**values)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"outcome": "unknown"},
        {"execution_mode": "unspecified"},
        {"duration_ms": float("nan")},
        {"duration_ms": 10**1000},
        {"estimated_cost_usd": -0.1},
        {"input_tokens": True},
        {"quality_score": 1.1},
        {"acceptance_criteria_total": 1, "acceptance_criteria_passed": 2},
        {"acceptance_criteria_total": 1},
        {"acceptance_criteria_passed": 1},
        {"duration_ms": 100, "time_to_first_token_ms": 101},
        {"measured_at": datetime(2026, 1, 1)},
        {"task_id": "spoof\u202e-id"},
        {"outcome": []},
        {"execution_mode": []},
    ],
)
def test_metrics_reject_invalid_measurements_and_identity(kwargs):
    with pytest.raises(ValueError):
        _sample(**kwargs)


def test_failed_outcome_requires_classification_and_other_outcomes_reject_it():
    with pytest.raises(ValueError):
        _sample(outcome="failed")
    with pytest.raises(ValueError):
        _sample(failure_category="timeout")


def test_total_tokens_is_unknown_when_either_counter_is_missing():
    assert _sample(input_tokens=100, output_tokens=None).total_tokens is None
    assert _sample().total_tokens == 150


def test_summary_includes_failed_and_partial_resource_consumption():
    samples = [
        _sample(run_id="success", outcome="succeeded", input_tokens=100, output_tokens=50, cost=0.01),
        _sample(run_id="failure", outcome="failed", input_tokens=200, output_tokens=25, cost=0.02, failure_category="timeout"),
        _sample(run_id="partial", outcome="partial", input_tokens=50, output_tokens=25, cost=0.005),
    ]
    summary = summarize_workflow_evaluations(samples, variant="baseline")
    assert summary.sample_count == 3
    assert summary.succeeded_count == 1
    assert summary.failed_count == 1
    assert summary.partial_count == 1
    assert summary.task_success_rate == pytest.approx(1 / 3)
    assert summary.total_measured_tokens == 450
    assert summary.tokens_per_successful_task == 450
    assert summary.total_measured_cost_usd == pytest.approx(0.035)
    assert summary.cost_per_successful_task_usd == pytest.approx(0.035)


def test_summary_does_not_invent_missing_metrics_or_hide_zero_success():
    samples = [
        _sample(run_id="failure", outcome="failed", input_tokens=None, output_tokens=10, cost=None, failure_category="provider"),
        _sample(run_id="cancelled", outcome="cancelled", input_tokens=None, output_tokens=None, cost=None),
    ]
    summary = summarize_workflow_evaluations(samples, variant="baseline")
    assert summary.task_success_rate == 0
    assert summary.tokens_per_successful_task is None
    assert summary.cost_per_successful_task_usd is None
    assert summary.average_duration_ms == 1200
    assert summary.token_measurement_sample_count == 0
    assert summary.cost_measurement_sample_count == 0


def test_summary_rejects_empty_and_mixed_input():
    with pytest.raises(ValueError):
        summarize_workflow_evaluations([], variant="baseline")
    with pytest.raises(TypeError):
        summarize_workflow_evaluations([object()], variant="baseline")



def test_successful_task_cost_and_token_rates_require_complete_measurement_coverage():
    samples = [
        _sample(run_id="known", outcome="succeeded"),
        _sample(
            run_id="unknown",
            outcome="failed",
            input_tokens=None,
            output_tokens=10,
            cost=None,
            failure_category="provider",
        ),
    ]
    summary = summarize_workflow_evaluations(samples, variant="baseline")
    assert summary.total_measured_tokens == 160
    assert summary.total_measured_cost_usd == pytest.approx(0.01)
    assert summary.token_measurement_sample_count == 1
    assert summary.cost_measurement_sample_count == 1
    assert summary.tokens_per_successful_task is None
    assert summary.cost_per_successful_task_usd is None


def _experiment(**overrides) -> EvaluationExperiment:
    values = {
        "experiment_id": "context-optimization-01",
        "objective": "Reduce context preparation and total task cost",
        "hypothesis": "Selective retrieval lowers total tokens without reducing quality",
        "baseline_variant": "baseline",
        "comparison_variants": ("optimized",),
        "variant_fingerprints": (
            ("baseline", "a" * 64),
            ("optimized", "b" * 64),
        ),
        "variable_under_test": "retrieval_strategy",
        "control_conditions": ("same workload version", "same model and harness"),
        "workload_versions": (
            ("repo-change-01", "trendscope-v1"),
            ("debugging-02", "trendscope-v1"),
        ),
        "metric_names": ("task_success_rate", "total_tokens", "duration_ms"),
        "success_criteria": ("quality score does not regress", "task success improves"),
        "regression_criteria": ("task success falls by more than 2%", "cost increases by more than 5%"),
        "max_runs": 20,
        "rollback_strategy": "restore baseline retrieval configuration",
        "created_at": datetime.now(timezone.utc),
        "max_cost_usd": 2.0,
        "max_duration_ms": 600000,
    }
    values.update(overrides)
    return EvaluationExperiment(**values)


def test_experiment_contract_captures_reproducible_controls_and_budgets():
    experiment = _experiment()
    assert experiment.baseline_variant == "baseline"
    assert experiment.comparison_variants == ("optimized",)
    assert experiment.max_runs == 20
    assert experiment.max_cost_usd == 2.0


@pytest.mark.parametrize(
    "kwargs",
    [
        {"comparison_variants": ()},
        {"comparison_variants": ("baseline",)},
        {"comparison_variants": ("optimized", "optimized")},
        {"variant_fingerprints": (("baseline", "a" * 64),)},
        {"variant_fingerprints": (("baseline", "a" * 64), ("other", "c" * 64))},
        {"variant_fingerprints": (("baseline", "A" * 64), ("optimized", "b" * 64))},
        {"control_conditions": ()},
        {"workload_versions": ()},
        {"metric_names": ()},
        {"success_criteria": ()},
        {"regression_criteria": ()},
        {"max_runs": 0},
        {"max_runs": True},
        {"max_cost_usd": float("inf")},
        {"max_duration_ms": -1},
        {"created_at": datetime(2026, 1, 1)},
        {"rollback_strategy": "bad" + chr(10) + "strategy"},
    ],
)
def test_experiment_contract_rejects_unsafe_or_unbounded_definitions(kwargs):
    with pytest.raises(ValueError):
        _experiment(**kwargs)


def test_variant_comparison_uses_paired_workloads_and_includes_failed_run_cost():
    samples = [
        _sample(
            run_id="base-success",
            task_id="task-a",
            variant="baseline",
            outcome="succeeded",
            input_tokens=100,
            output_tokens=50,
            cost=0.02,
            duration_ms=1000,
            quality_score=0.9,
        ),
        _sample(
            run_id="new-success",
            task_id="task-a",
            variant="optimized",
            outcome="succeeded",
            input_tokens=70,
            output_tokens=40,
            cost=0.015,
            duration_ms=900,
            quality_score=0.95,
        ),
        _sample(
            run_id="base-failure",
            task_id="task-b",
            variant="baseline",
            outcome="failed",
            input_tokens=200,
            output_tokens=50,
            cost=0.03,
            duration_ms=2000,
            failure_category="timeout",
        ),
        _sample(
            run_id="new-failure",
            task_id="task-b",
            variant="optimized",
            outcome="failed",
            input_tokens=150,
            output_tokens=25,
            cost=0.025,
            duration_ms=1500,
            failure_category="timeout",
        ),
    ]
    result = compare_workflow_evaluation_variants(
        samples,
        baseline_variant="baseline",
        comparison_variant="optimized",
    )
    assert result.paired_sample_count == 2
    assert result.all_samples_paired is True
    assert result.quality_comparable is False
    assert result.task_success_rate_delta == 0
    assert result.quality_score_delta == pytest.approx(0.05)
    assert result.average_tokens_per_run_delta == -57.5
    assert result.average_duration_per_run_delta == -300
    assert result.average_cost_per_run_delta == pytest.approx(-0.005)
    assert result.baseline.total_measured_cost_usd == pytest.approx(0.05)
    assert result.comparison.total_measured_cost_usd == pytest.approx(0.04)


def test_variant_comparison_marks_duplicate_and_unmatched_workloads_non_comparable():
    samples = [
        _sample(run_id="base-1", task_id="task-a", variant="baseline"),
        _sample(run_id="base-2", task_id="task-a", variant="baseline"),
        _sample(run_id="new-1", task_id="task-a", variant="optimized"),
        _sample(run_id="new-2", task_id="task-b", variant="optimized"),
    ]
    result = compare_workflow_evaluation_variants(
        samples,
        baseline_variant="baseline",
        comparison_variant="optimized",
    )
    assert result.paired_sample_count == 0
    assert result.unmatched_baseline_sample_count == 2
    assert result.unmatched_comparison_sample_count == 2
    assert result.all_samples_paired is False
    assert result.quality_comparable is False
    assert result.average_tokens_per_run_delta is None


def test_variant_comparison_rejects_identical_variant_names():
    with pytest.raises(ValueError):
        compare_workflow_evaluation_variants(
            [_sample()], baseline_variant="baseline", comparison_variant="baseline"
        )


def test_variant_comparison_does_not_pair_different_dataset_versions():
    samples = [
        _sample(run_id="base", task_id="task-a", variant="baseline", dataset_version="v1"),
        _sample(run_id="new", task_id="task-a", variant="optimized", dataset_version="v2"),
    ]
    result = compare_workflow_evaluation_variants(
        samples,
        baseline_variant="baseline",
        comparison_variant="optimized",
    )
    assert result.paired_sample_count == 0
    assert result.quality_comparable is False


def test_unknown_execution_mode_is_explicitly_representable():
    assert _sample(execution_mode="unknown").execution_mode == "unknown"



@pytest.mark.parametrize("max_runs", [0, -1, 100001, True])
def test_experiment_run_budget_is_finite_and_positive(max_runs):
    with pytest.raises(ValueError, match="max_runs"):
        _experiment(max_runs=max_runs)
