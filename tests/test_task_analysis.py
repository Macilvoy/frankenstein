from __future__ import annotations

import pytest

from core.orchestrator.models import TaskRequest
from core.orchestrator.task_analysis import TaskAnalysis, TaskEvidence, TaskAnalyzer


def test_analysis_keeps_capabilities_advisory():
    analysis = TaskAnalysis(
        suggested_task_type="implementation",
        suggested_capabilities=("coding", "repository-read"),
        acceptance_criteria=("All tests pass",),
        evidence=(TaskEvidence("request", "Implement the feature", 0, 21),),
        confidence=0.82,
        analyzer_id="fixture",
    )
    assert analysis.suggested_capabilities == ("coding", "repository-read")
    assert not hasattr(analysis, "required_capabilities")


def test_empty_analysis_is_valid_for_uncertain_tasks():
    analysis = TaskAnalysis()
    assert analysis.suggested_task_type is None
    assert analysis.suggested_capabilities == ()
    assert analysis.confidence == 0.0


def test_evidence_rejects_unknown_source():
    with pytest.raises(ValueError, match="source field"):
        TaskEvidence("environment", "Windows")


def test_evidence_rejects_offsets_for_non_request_fields():
    with pytest.raises(ValueError, match="request field"):
        TaskEvidence("acceptance_criteria", "Tests pass", 0, 10)


def test_evidence_rejects_invalid_offsets():
    with pytest.raises(ValueError, match="offsets"):
        TaskEvidence("request", "text", 4, 2)


def test_analysis_rejects_duplicate_capability_suggestions():
    with pytest.raises(ValueError, match="unique"):
        TaskAnalysis(suggested_capabilities=("coding", "CODING"))


def test_analysis_rejects_invalid_confidence():
    with pytest.raises(ValueError, match="confidence"):
        TaskAnalysis(confidence=1.1)


def test_analyzer_protocol_is_structural():
    class FixtureAnalyzer:
        def analyze(self, request: TaskRequest) -> TaskAnalysis:
            return TaskAnalysis(analyzer_id="fixture")

    analyzer: TaskAnalyzer = FixtureAnalyzer()
    assert analyzer.analyze(TaskRequest("Build a feature")).analyzer_id == "fixture"
