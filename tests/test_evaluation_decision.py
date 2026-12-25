from datetime import datetime, timezone

from core.evaluation.contracts import TaskEvaluationMetrics, compare_workflow_evaluation_variants
from core.evaluation.decision import (
    EvaluationDecisionPolicy,
    evaluate_workflow_comparison,
)


def _comparison(
    *,
    candidate_quality=0.9,
    candidate_cost=0.015,
    candidate_duration=950.0,
):
    samples = []
    for index in range(3):
        task_id = f"task-{index}"
        for variant in ("baseline", "candidate"):
            candidate = variant == "candidate"
            samples.append(TaskEvaluationMetrics(
                task_id=task_id,
                run_id=f"{variant}-{index}",
                workload_id="workload-a",
                dataset_version="v1",
                variant=variant,
                outcome="succeeded",
                measured_at=datetime.now(timezone.utc),
                execution_mode="local",
                duration_ms=(candidate_duration if candidate else 1000.0),
                estimated_cost_usd=(candidate_cost if candidate else 0.02),
                quality_score=(candidate_quality if candidate else 0.8),
            ))
    return compare_workflow_evaluation_variants(
        samples, baseline_variant="baseline", comparison_variant="candidate",
    )


def test_regression_gate_accepts_paired_quality_and_cost_improvement():
    decision = evaluate_workflow_comparison(_comparison())
    assert decision.status == "accepted"
    assert decision.paired_sample_count == 3
    assert decision.reasons


def test_regression_gate_rejects_quality_regression():
    decision = evaluate_workflow_comparison(
        _comparison(candidate_quality=0.5, candidate_cost=0.02, candidate_duration=1000.0),
        EvaluationDecisionPolicy(max_quality_regression=0.1),
    )
    assert decision.status == "rejected"
    assert any("quality regressed" in reason for reason in decision.reasons)


def test_regression_gate_requires_complete_cost_measurements():
    samples = []
    for index in range(3):
        for variant in ("baseline", "candidate"):
            samples.append(TaskEvaluationMetrics(
                task_id=f"task-{index}",
                run_id=f"{variant}-{index}",
                workload_id="workload-a",
                dataset_version="v1",
                variant=variant,
                outcome="succeeded",
                measured_at=datetime.now(timezone.utc),
                execution_mode="local",
                duration_ms=1000,
                estimated_cost_usd=None if variant == "candidate" else 0.02,
                quality_score=0.8,
            ))
    comparison = compare_workflow_evaluation_variants(
        samples, baseline_variant="baseline", comparison_variant="candidate",
    )
    decision = evaluate_workflow_comparison(comparison)
    assert decision.status == "insufficient_data"
    assert any("cost measurements" in reason for reason in decision.reasons)


def test_regression_gate_does_not_accept_a_non_improving_candidate():
    decision = evaluate_workflow_comparison(
        _comparison(candidate_quality=0.8, candidate_cost=0.02, candidate_duration=1000.0),
    )
    assert decision.status == "no_improvement"
