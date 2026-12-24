from datetime import datetime, timezone

import pytest

from core.evaluation.contracts import EvaluationWorkload, TaskEvaluationMetrics
from core.evaluation.quality import (
    AcceptanceCriterionResult,
    RuleBasedQualityEvaluator,
    TaskQualityAssessment,
    apply_quality_assessment,
    create_human_quality_assessment,
)


def _workload():
    return EvaluationWorkload(
        workload_id="quality-workload",
        category="coding",
        expected_outcome="Reviewed implementation",
        acceptance_criteria=("Tests pass", "No unrelated changes"),
        evaluation_method="deterministic_checks",
        privacy_classification="local_metadata",
        dataset_version="v1",
    )


def _sample():
    return TaskEvaluationMetrics(
        task_id="task-1", run_id="run-1",
        workload_id="quality-workload", dataset_version="v1",
        variant="baseline", outcome="succeeded",
        measured_at=datetime.now(timezone.utc), execution_mode="local",
        duration_ms=100,
    )


def test_rule_based_evaluator_creates_evidence_backed_quality_score():
    workload = _workload()
    sample = _sample()
    evaluator = RuleBasedQualityEvaluator(
        "repo-checks-v1",
        {
            "Tests pass": lambda workload, criterion, result: (True, "test:run-42"),
            "No unrelated changes": lambda workload, criterion, result: (False, None),
        },
    )
    assessment = evaluator.evaluate(workload, sample, execution_result=object())
    enriched = apply_quality_assessment(sample, workload, assessment)

    assert enriched.acceptance_criteria_total == 2
    assert enriched.acceptance_criteria_passed == 1
    assert enriched.quality_score == 0.5
    assert assessment.criteria[0].evidence_reference == "test:run-42"


def test_unknown_quality_criterion_does_not_become_a_failure_or_pass():
    workload = _workload()
    sample = _sample()
    evaluator = RuleBasedQualityEvaluator(
        "partial-checks-v1",
        {"Tests pass": lambda workload, criterion, result: (True, "test:run-42")},
    )
    assessment = evaluator.evaluate(workload, sample, execution_result=None)
    enriched = apply_quality_assessment(sample, workload, assessment)

    assert assessment.criteria[1].passed is None
    assert enriched.acceptance_criteria_total is None
    assert enriched.acceptance_criteria_passed is None
    assert enriched.quality_score is None


def test_quality_evaluator_rejects_pass_without_evidence():
    workload = _workload()
    evaluator = RuleBasedQualityEvaluator(
        "invalid-checker",
        {"Tests pass": lambda workload, criterion, result: (True, None)},
    )
    with pytest.raises(ValueError, match="requires an evidence"):
        evaluator.evaluate(workload, _sample(), execution_result=None)


def test_quality_assessment_must_match_the_metric_identity_and_criteria():
    workload = _workload()
    sample = _sample()
    assessment = TaskQualityAssessment(
        task_id="other-task",
        run_id=sample.run_id,
        workload_id=workload.workload_id,
        dataset_version=workload.dataset_version,
        evaluator_id="manual-review-v1",
        assessed_at=datetime.now(timezone.utc),
        criteria=(
            AcceptanceCriterionResult("Tests pass", True, "test:1"),
            AcceptanceCriterionResult("No unrelated changes", False),
        ),
    )
    with pytest.raises(ValueError, match="identity"):
        apply_quality_assessment(sample, workload, assessment)



def test_human_quality_assessment_binds_reviewer_and_exact_workload_criteria():
    workload = _workload()
    sample = _sample()
    assessment = create_human_quality_assessment(
        workload,
        sample,
        reviewer_id="reviewer-local",
        criteria=(
            AcceptanceCriterionResult("Tests pass", True, "review:evidence-1"),
            AcceptanceCriterionResult("No unrelated changes", False),
        ),
    )
    enriched = apply_quality_assessment(sample, workload, assessment)
    assert assessment.evaluator_id == "human:reviewer-local"
    assert enriched.quality_score == 0.5
    assert enriched.quality_evidence_references == ("review:evidence-1",)


def test_human_quality_assessment_rejects_wrong_criterion_order():
    with pytest.raises(ValueError, match="declared order"):
        create_human_quality_assessment(
            _workload(), _sample(), reviewer_id="reviewer-local",
            criteria=(
                AcceptanceCriterionResult("No unrelated changes", False),
                AcceptanceCriterionResult("Tests pass", True, "review:evidence-1"),
            ),
        )
