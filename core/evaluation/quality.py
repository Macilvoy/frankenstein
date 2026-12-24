from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Callable, Mapping
import unicodedata

from core.evaluation.contracts import EvaluationWorkload, TaskEvaluationMetrics


@dataclass(frozen=True, slots=True)
class AcceptanceCriterionResult:
    criterion: str
    passed: bool | None
    evidence_reference: str | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.criterion, str) or not self.criterion.strip()
            or self.criterion != self.criterion.strip() or len(self.criterion) > 2048
            or any(unicodedata.category(char) in {"Cc", "Cf"} for char in self.criterion)
        ):
            raise ValueError("criterion must be a trimmed, control-free string.")
        if self.passed is not None and not isinstance(self.passed, bool):
            raise TypeError("passed must be a boolean or None.")
        reference = self.evidence_reference
        if reference is not None and (
            not isinstance(reference, str) or not reference.strip()
            or reference != reference.strip() or len(reference) > 512
            or any(unicodedata.category(char) in {"Cc", "Cf"} for char in reference)
        ):
            raise ValueError("evidence_reference must be trimmed, safe, and at most 512 characters.")
        if self.passed is True and reference is None:
            raise ValueError("A passed criterion requires an evidence reference.")
        if self.passed is None and reference is not None:
            raise ValueError("An unknown criterion cannot claim an evidence reference.")


@dataclass(frozen=True, slots=True)
class TaskQualityAssessment:
    task_id: str
    run_id: str
    workload_id: str
    dataset_version: str
    evaluator_id: str
    assessed_at: datetime
    criteria: tuple[AcceptanceCriterionResult, ...]

    def __post_init__(self) -> None:
        for name in ("task_id", "run_id", "workload_id", "dataset_version", "evaluator_id"):
            value = getattr(self, name)
            if (
                not isinstance(value, str) or not value.strip()
                or value != value.strip()
                or any(unicodedata.category(char) in {"Cc", "Cf"} for char in value)
            ):
                raise ValueError(f"{name} must be a trimmed, control-free string.")
        if (
            not isinstance(self.assessed_at, datetime)
            or self.assessed_at.tzinfo is None
            or self.assessed_at.utcoffset() is None
        ):
            raise ValueError("assessed_at must be timezone-aware.")
        if not isinstance(self.criteria, tuple) or not self.criteria or len(self.criteria) > 1000:
            raise ValueError("criteria must be a non-empty tuple of at most 1000 entries.")
        if any(not isinstance(item, AcceptanceCriterionResult) for item in self.criteria):
            raise TypeError("criteria must contain AcceptanceCriterionResult values.")
        names = tuple(item.criterion for item in self.criteria)
        if len(set(names)) != len(names):
            raise ValueError("Assessment criteria must be unique.")


CriterionChecker = Callable[
    [EvaluationWorkload, str, object],
    tuple[bool | None, str | None],
]


@dataclass(frozen=True, slots=True, init=False)
class RuleBasedQualityEvaluator:
    """Apply injected deterministic criterion checkers without persisting outputs."""

    evaluator_id: str
    criterion_checkers: Mapping[str, CriterionChecker]

    def __init__(
        self,
        evaluator_id: str,
        criterion_checkers: Mapping[str, CriterionChecker],
    ) -> None:
        if (
            not isinstance(evaluator_id, str) or not evaluator_id.strip()
            or evaluator_id != evaluator_id.strip()
            or any(unicodedata.category(char) in {"Cc", "Cf"} for char in evaluator_id)
        ):
            raise ValueError("evaluator_id must be a trimmed, control-free string.")
        if not isinstance(criterion_checkers, Mapping):
            raise TypeError("criterion_checkers must be a mapping.")
        if len(criterion_checkers) > 1000:
            raise ValueError("criterion_checkers cannot contain more than 1000 entries.")
        snapshot = {}
        for criterion, checker in criterion_checkers.items():
            if (
                not isinstance(criterion, str) or not criterion.strip()
                or criterion != criterion.strip()
                or any(unicodedata.category(char) in {"Cc", "Cf"} for char in criterion)
                or not callable(checker)
            ):
                raise ValueError("criterion_checkers contains an invalid criterion or callback.")
            snapshot[criterion] = checker
        object.__setattr__(self, "evaluator_id", evaluator_id)
        object.__setattr__(self, "criterion_checkers", MappingProxyType(snapshot))

    def evaluate(
        self,
        workload: EvaluationWorkload,
        sample: TaskEvaluationMetrics,
        execution_result: object,
    ) -> TaskQualityAssessment:
        if not isinstance(workload, EvaluationWorkload):
            raise TypeError("workload must be an EvaluationWorkload.")
        if not isinstance(sample, TaskEvaluationMetrics):
            raise TypeError("sample must be TaskEvaluationMetrics.")
        if (
            sample.workload_id != workload.workload_id
            or sample.dataset_version != workload.dataset_version
        ):
            raise ValueError("The metric sample does not match the evaluated workload.")
        results = []
        for criterion in workload.acceptance_criteria:
            checker = self.criterion_checkers.get(criterion)
            if checker is None:
                results.append(AcceptanceCriterionResult(criterion, None))
                continue
            outcome = checker(workload, criterion, execution_result)
            if not isinstance(outcome, tuple) or len(outcome) != 2:
                raise TypeError("A criterion checker must return (passed, evidence_reference).")
            results.append(AcceptanceCriterionResult(criterion, outcome[0], outcome[1]))
        return TaskQualityAssessment(
            task_id=sample.task_id,
            run_id=sample.run_id,
            workload_id=sample.workload_id,
            dataset_version=sample.dataset_version,
            evaluator_id=self.evaluator_id,
            assessed_at=datetime.now(timezone.utc),
            criteria=tuple(results),
        )


def apply_quality_assessment(
    sample: TaskEvaluationMetrics,
    workload: EvaluationWorkload,
    assessment: TaskQualityAssessment,
) -> TaskEvaluationMetrics:
    """Return a metric snapshot enriched only by a matching complete assessment."""
    if not isinstance(sample, TaskEvaluationMetrics):
        raise TypeError("sample must be TaskEvaluationMetrics.")
    if not isinstance(workload, EvaluationWorkload):
        raise TypeError("workload must be an EvaluationWorkload.")
    if not isinstance(assessment, TaskQualityAssessment):
        raise TypeError("assessment must be a TaskQualityAssessment.")
    if (
        assessment.task_id != sample.task_id
        or assessment.run_id != sample.run_id
        or assessment.workload_id != workload.workload_id
        or assessment.dataset_version != workload.dataset_version
        or sample.workload_id != workload.workload_id
        or sample.dataset_version != workload.dataset_version
    ):
        raise ValueError("The quality assessment identity does not match the metric sample.")
    if tuple(item.criterion for item in assessment.criteria) != workload.acceptance_criteria:
        raise ValueError("The quality assessment must cover workload criteria in their declared order.")
    if any(item.passed is None for item in assessment.criteria):
        return replace(
            sample,
            acceptance_criteria_total=None,
            acceptance_criteria_passed=None,
            quality_score=None,
            quality_evaluator_id=assessment.evaluator_id,
            quality_evidence_references=tuple(dict.fromkeys(
                item.evidence_reference for item in assessment.criteria
                if item.evidence_reference is not None
            )),
            quality_assessed_at=assessment.assessed_at,
        )
    passed = sum(item.passed is True for item in assessment.criteria)
    total = len(assessment.criteria)
    return replace(
        sample,
        acceptance_criteria_total=total,
        acceptance_criteria_passed=passed,
        quality_score=passed / total,
        quality_evaluator_id=assessment.evaluator_id,
        quality_evidence_references=tuple(dict.fromkeys(
            item.evidence_reference for item in assessment.criteria
            if item.evidence_reference is not None
        )),
        quality_assessed_at=assessment.assessed_at,
    )



def create_human_quality_assessment(
    workload: EvaluationWorkload,
    sample: TaskEvaluationMetrics,
    *,
    reviewer_id: str,
    criteria: tuple[AcceptanceCriterionResult, ...],
    assessed_at: datetime | None = None,
) -> TaskQualityAssessment:
    """Create a provenance-bound human review without retaining execution output."""
    if not isinstance(workload, EvaluationWorkload):
        raise TypeError("workload must be an EvaluationWorkload.")
    if not isinstance(sample, TaskEvaluationMetrics):
        raise TypeError("sample must be TaskEvaluationMetrics.")
    if (
        not isinstance(reviewer_id, str) or not reviewer_id.strip()
        or reviewer_id != reviewer_id.strip() or len(reviewer_id) > 128
        or any(unicodedata.category(char) in {"Cc", "Cf"} for char in reviewer_id)
    ):
        raise ValueError("reviewer_id must be a trimmed, control-free identifier.")
    if not isinstance(criteria, tuple) or any(
        not isinstance(item, AcceptanceCriterionResult) for item in criteria
    ):
        raise TypeError("criteria must be a tuple of AcceptanceCriterionResult values.")
    if tuple(item.criterion for item in criteria) != workload.acceptance_criteria:
        raise ValueError("Human review must cover the workload criteria in declared order.")
    return TaskQualityAssessment(
        task_id=sample.task_id,
        run_id=sample.run_id,
        workload_id=sample.workload_id,
        dataset_version=sample.dataset_version,
        evaluator_id=f"human:{reviewer_id}",
        assessed_at=assessed_at or datetime.now(timezone.utc),
        criteria=criteria,
    )
