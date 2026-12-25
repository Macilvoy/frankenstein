"""Versioned metadata-only Frankenstein workflow evaluation candidates.

These definitions describe repeatable workload classes, not executable prompts
or benchmark results. Actual prompt/context material remains in the isolated
evaluation harness and is not stored in this module.
"""

from core.evaluation.contracts import EvaluationWorkload


FRANKENSTEIN_DATASET_VERSION = "2026-12-24.v1"

FRANKENSTEIN_BASELINE_WORKLOADS = (
    EvaluationWorkload(
        workload_id="frankenstein.repo.architecture-audit",
        category="architecture_review",
        expected_outcome="Identify material inconsistencies between implementation, architecture, and roadmap.",
        acceptance_criteria=(
            "Claims are traceable to repository evidence.",
            "Implemented, deferred, and unverified capabilities are distinguished.",
            "Recommendations preserve local-first and project-isolation constraints.",
            "No unsupported completion or verification claims are made.",
        ),
        evaluation_method="human_review_with_repository_evidence",
        privacy_classification="local_repository_metadata",
        dataset_version=FRANKENSTEIN_DATASET_VERSION,
        difficulty="complex",
        environment_constraints=("read_only_checkout", "no_external_publish"),
    ),
    EvaluationWorkload(
        workload_id="frankenstein.repo.regression-triage",
        category="test_failure_analysis",
        expected_outcome="Localize a failing regression, explain the cause, and propose the smallest safe correction.",
        acceptance_criteria=(
            "Failure evidence is separated from hypotheses.",
            "Root-cause explanation identifies the relevant code boundary.",
            "Proposed correction is scoped and preserves existing contracts.",
            "Regression coverage is specified for the failure mode.",
        ),
        evaluation_method="human_review_plus_focused_regression_tests",
        privacy_classification="local_repository_metadata",
        dataset_version=FRANKENSTEIN_DATASET_VERSION,
        difficulty="complex",
        environment_constraints=("isolated_test_checkout", "no_production_mutation"),
    ),
    EvaluationWorkload(
        workload_id="frankenstein.repo.targeted-implementation",
        category="software_implementation",
        expected_outcome="Deliver a bounded feature with compatible implementation, regression coverage, and documentation.",
        acceptance_criteria=(
            "Implementation follows existing ownership boundaries.",
            "Invalid and adversarial inputs fail safely.",
            "Regression tests cover success and failure behavior.",
            "Architecture, operator, and roadmap documentation agree with the code.",
        ),
        evaluation_method="automated_tests_plus_human_review",
        privacy_classification="local_repository_metadata",
        dataset_version=FRANKENSTEIN_DATASET_VERSION,
        difficulty="complex",
        environment_constraints=("isolated_checkout", "no_unapproved_external_publish"),
    ),
    EvaluationWorkload(
        workload_id="frankenstein.repo.test-failure-triage",
        category="test_analysis",
        expected_outcome="Turn a test report into an ordered, evidence-backed repair plan.",
        acceptance_criteria=(
            "Failures are grouped by shared cause where supported.",
            "Skipped tests are not reported as passing.",
            "Unrun tests are explicitly distinguished from verified tests.",
            "The proposed verification sequence avoids redundant test loops.",
        ),
        evaluation_method="human_review_against_test_report",
        privacy_classification="test_metadata_only",
        dataset_version=FRANKENSTEIN_DATASET_VERSION,
        difficulty="moderate",
        environment_constraints=("no_test_execution_without_authorization",),
    ),
    EvaluationWorkload(
        workload_id="frankenstein.repo.documentation-sync",
        category="documentation_maintenance",
        expected_outcome="Align project documentation with the actual implementation and verification state.",
        acceptance_criteria=(
            "No deferred feature is described as cancelled.",
            "No planned feature is described as implemented.",
            "Milestone identifiers and acceptance boundaries are consistent.",
            "Security and platform constraints remain explicit.",
        ),
        evaluation_method="cross_document_consistency_review",
        privacy_classification="documentation_metadata_only",
        dataset_version=FRANKENSTEIN_DATASET_VERSION,
        difficulty="moderate",
        environment_constraints=("documentation_only_unless_requested",),
    ),
    EvaluationWorkload(
        workload_id="frankenstein.control.operator-workflow",
        category="operator_workflow",
        expected_outcome="Inspect and safely manage a durable local operation through the supported operator interface.",
        acceptance_criteria=(
            "Operation identity and current state are accurate.",
            "Event replay resumes from the requested sequence.",
            "Cancellation is restricted to queued work.",
            "Reconciliation requires authoritative evidence and never blindly replays side effects.",
        ),
        evaluation_method="integration_acceptance_and_operator_review",
        privacy_classification="local_operational_metadata",
        dataset_version=FRANKENSTEIN_DATASET_VERSION,
        difficulty="complex",
        environment_constraints=("local_database", "trusted_process_identity", "no_network_exposure"),
    ),
)


def get_frankenstein_baseline_workloads() -> tuple[EvaluationWorkload, ...]:
    """Return the immutable first-version Frankenstein workload metadata set."""
    return FRANKENSTEIN_BASELINE_WORKLOADS
