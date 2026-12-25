from __future__ import annotations

import pytest

from core.orchestrator.models import TaskRequest
from core.orchestrator.task_analysis import (
    TaskAnalysis, TaskEvidence, TaskAnalyzer, validate_task_analysis,
    ExplicitTaskAnalyzer,
    analyze_task_request, approve_task_analysis,
    validate_approved_task_analysis,
)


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



def test_evidence_validation_accepts_exact_request_excerpt():
    request = TaskRequest("Implement the feature and add tests")
    analysis = TaskAnalysis(
        suggested_capabilities=("coding",),
        evidence=(TaskEvidence("request", "Implement the feature", 0, 21),),
    )
    assert validate_task_analysis(request, analysis) is analysis


def test_evidence_validation_rejects_forged_request_excerpt():
    request = TaskRequest("Implement the feature")
    analysis = TaskAnalysis(
        evidence=(TaskEvidence("request", "Delete the project", 0, 18),),
    )
    with pytest.raises(ValueError, match="does not match"):
        validate_task_analysis(request, analysis)


def test_evidence_validation_checks_structured_request_fields():
    request = TaskRequest(
        "Build it",
        explicit_requirements=("Must support Python",),
    )
    valid = TaskAnalysis(
        evidence=(TaskEvidence("explicit_requirements", "support Python"),),
    )
    invalid = TaskAnalysis(
        evidence=(TaskEvidence("explicit_requirements", "support Rust"),),
    )
    assert validate_task_analysis(request, valid) is valid
    with pytest.raises(ValueError, match="not present"):
        validate_task_analysis(request, invalid)


def test_evidence_validation_rejects_out_of_range_offsets():
    request = TaskRequest("Short request")
    analysis = TaskAnalysis(
        evidence=(TaskEvidence("request", "x", 0, 99),),
    )
    with pytest.raises(ValueError, match="exceed"):
        validate_task_analysis(request, analysis)



def test_analyze_task_request_invokes_configured_analyzer_and_validates_evidence():
    request = TaskRequest("Implement the feature")

    class FixtureAnalyzer:
        def analyze(self, supplied):
            assert supplied is request
            return TaskAnalysis(
                suggested_capabilities=("coding",),
                evidence=(TaskEvidence("request", "Implement", 0, 9),),
                analyzer_id="fixture",
            )

    result = analyze_task_request(request, FixtureAnalyzer())
    assert result.analyzer_id == "fixture"


def test_analyze_task_request_rejects_forged_analyzer_evidence():
    request = TaskRequest("Implement the feature")

    class ForgedAnalyzer:
        def analyze(self, supplied):
            return TaskAnalysis(
                evidence=(TaskEvidence("request", "Delete everything", 0, 16),),
            )

    with pytest.raises(ValueError, match="does not match"):
        analyze_task_request(request, ForgedAnalyzer())


def test_approval_uses_only_explicitly_supplied_planning_values():
    request = TaskRequest("Build a website")
    analysis = TaskAnalysis(
        suggested_task_type="implementation",
        suggested_capabilities=("browser", "coding"),
        acceptance_criteria=("Looks good",),
        analyzer_id="fixture",
    )
    approved = approve_task_analysis(
        request,
        analysis,
        approved_by="user",
        task_type="implementation",
        required_capabilities=("coding",),
        acceptance_criteria=("Must include tests",),
    )

    assert approved.required_capabilities == ("coding",)
    assert approved.acceptance_criteria == ("Must include tests",)
    assert "browser" not in approved.required_capabilities
    assert "Looks good" not in approved.acceptance_criteria


def test_approval_revalidates_evidence_before_accepting():
    request = TaskRequest("Build a website")
    analysis = TaskAnalysis(
        evidence=(TaskEvidence("request", "Run shell", 0, 9),),
    )
    with pytest.raises(ValueError, match="does not match"):
        approve_task_analysis(
            request,
            analysis,
            approved_by="user",
            task_type=None,
            required_capabilities=(),
            acceptance_criteria=(),
        )


def test_approval_requires_reviewer_identity():
    with pytest.raises(ValueError, match="approved_by"):
        approve_task_analysis(
            TaskRequest("Build a website"),
            TaskAnalysis(),
            approved_by=" ",
            task_type=None,
            required_capabilities=(),
            acceptance_criteria=(),
        )



def test_explicit_analyzer_preserves_only_user_authored_criteria_without_inference():
    request = TaskRequest(
        "Create an application",
        explicit_requirements=("Use Python",),
        acceptance_criteria=("All tests pass", "Document setup"),
    )
    analysis = analyze_task_request(request, ExplicitTaskAnalyzer())

    assert analysis.suggested_task_type is None
    assert analysis.suggested_capabilities == ()
    assert analysis.acceptance_criteria == request.acceptance_criteria
    assert all(item.source_field == "acceptance_criteria" for item in analysis.evidence)
    assert analysis.analyzer_id == "explicit-request"



def test_approved_analysis_is_bound_to_exact_request_and_analysis():
    request = TaskRequest("Build a website")
    analysis = TaskAnalysis(
        suggested_capabilities=("coding",),
        evidence=(TaskEvidence("request", "Build a website", 0, 15),),
        analyzer_id="fixture",
    )
    approved = approve_task_analysis(
        request, analysis, approved_by="reviewer",
        task_type="implementation", required_capabilities=("coding",),
        acceptance_criteria=("Tests pass",),
    )

    assert validate_approved_task_analysis(request, analysis, approved) is approved
    payload = approved.to_event_payload()
    assert payload["request_fingerprint"]
    assert payload["analysis_fingerprint"]
    assert "evidence" not in payload
    assert "approved_by" not in payload


def test_approved_analysis_cannot_be_reused_for_changed_request():
    request = TaskRequest("Build a website")
    analysis = TaskAnalysis(analyzer_id="fixture")
    approved = approve_task_analysis(
        request, analysis, approved_by="reviewer",
        task_type=None, required_capabilities=(), acceptance_criteria=(),
    )

    with pytest.raises(ValueError, match="stale"):
        validate_approved_task_analysis(
            TaskRequest("Delete a website"), analysis, approved
        )


def test_approved_analysis_cannot_be_reused_for_changed_analysis():
    request = TaskRequest("Build a website")
    analysis = TaskAnalysis(suggested_capabilities=("coding",), analyzer_id="fixture")
    approved = approve_task_analysis(
        request, analysis, approved_by="reviewer",
        task_type="implementation", required_capabilities=("coding",),
        acceptance_criteria=(),
    )

    with pytest.raises(ValueError, match="stale"):
        validate_approved_task_analysis(
            request, TaskAnalysis(suggested_capabilities=("shell",), analyzer_id="fixture"),
            approved,
        )


def test_approved_analysis_requires_a_human_reviewer_identity():
    with pytest.raises(ValueError, match="reserved"):
        approve_task_analysis(
            TaskRequest("Build a website"), TaskAnalysis(),
            approved_by="orchestrator", task_type=None,
            required_capabilities=(), acceptance_criteria=(),
        )
