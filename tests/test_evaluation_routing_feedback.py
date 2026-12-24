from datetime import datetime, timezone

from core.evaluation.contracts import TaskEvaluationMetrics
from core.evaluation.decision import EvaluationDecision
from core.evaluation.live_executor import EvaluationRoute
from core.evaluation.routing_feedback import build_evaluation_routing_feedback


def _sample(variant, index, *, cost=0.01):
    return TaskEvaluationMetrics(
        task_id=f"task-{index}",
        run_id=f"{variant}-{index}",
        workload_id="workflow",
        dataset_version="v1",
        variant=variant,
        outcome="succeeded",
        measured_at=datetime.now(timezone.utc),
        execution_mode="local",
        model_id="local/model",
        harness_id="hermes",
        duration_ms=100.0,
        estimated_cost_usd=cost,
        quality_score=0.9,
    )


def test_routing_feedback_requires_accepted_decision_and_complete_measurements():
    samples = tuple(
        [_sample("baseline", index) for index in range(5)]
        + [_sample("candidate", index) for index in range(5)]
    )
    decision = EvaluationDecision(
        status="accepted",
        paired_sample_count=5,
        reasons=("Candidate passed the paired decision gate.",),
        decision_id="decision-" + "a" * 32,
    )
    report = build_evaluation_routing_feedback(
        samples,
        baseline_variant="baseline",
        variant="candidate",
        route=EvaluationRoute("hermes", "local/model"),
        decision=decision,
        minimum_samples=5,
    )
    assert report.eligible_for_operator_review is True
    assert report.candidate_profile["quality_score"] == 0.9
    assert report.candidate_profile["latency_seconds"] == 0.1
    assert report.candidate_profile["estimated_cost"] == 0.01
    assert report.candidate_profile["metadata"]["evaluation_decision_id"] == decision.decision_id


def test_routing_feedback_refuses_to_invent_missing_cost_measurements():
    samples = tuple(
        [_sample("baseline", index) for index in range(5)]
        + [_sample("candidate", index, cost=None) for index in range(5)]
    )
    decision = EvaluationDecision(
        status="accepted",
        paired_sample_count=5,
        reasons=("Candidate passed the paired decision gate.",),
        decision_id="decision-" + "b" * 32,
    )
    report = build_evaluation_routing_feedback(
        samples,
        baseline_variant="baseline",
        variant="candidate",
        route=EvaluationRoute("omp", "local/model"),
        decision=decision,
        minimum_samples=5,
    )
    assert report.eligible_for_operator_review is False
    assert any("cost-per-successful-task" in reason for reason in report.reasons)
    assert report.candidate_profile is None
