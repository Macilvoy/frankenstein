from dataclasses import asdict
from datetime import datetime, timezone
import json

import pytest

from core.cli import _build_parser, _evaluation_experiment_from_file
from core.evaluation import EvaluationExperiment


def _experiment():
    return EvaluationExperiment(
        experiment_id="cli-experiment",
        objective="Compare context strategies",
        hypothesis="Candidate preserves quality with lower cost",
        baseline_variant="baseline",
        comparison_variants=("candidate",),
        variant_fingerprints=(("baseline", "a" * 64), ("candidate", "b" * 64)),
        variable_under_test="context_strategy",
        control_conditions=("same workload version",),
        workload_versions=(("workload-a", "v1"),),
        metric_names=("quality_score", "estimated_cost_usd"),
        success_criteria=("quality does not regress",),
        regression_criteria=("cost does not increase",),
        max_runs=2,
        rollback_strategy="restore baseline",
        created_at=datetime.now(timezone.utc),
    )


def test_evaluation_cli_parser_exposes_experiment_operations():
    listing = _build_parser().parse_args(["evaluation", "experiments", "list", "--limit", "20"])
    assert listing.evaluation_action == "list"
    assert listing.limit == 20

    create = _build_parser().parse_args(["evaluation", "experiments", "create", "experiment.json"])
    assert create.definition.name == "experiment.json"

    samples = _build_parser().parse_args([
        "evaluation", "experiments", "samples", "exp-1", "--variant", "candidate",
    ])
    assert samples.experiment_id == "exp-1"
    assert samples.variant == "candidate"

    compare = _build_parser().parse_args([
        "evaluation", "experiments", "compare", "exp-1", "--variant", "candidate",
    ])
    assert compare.comparison_variant == "candidate"


def test_evaluation_experiment_json_file_rehydrates_contract(tmp_path):
    experiment = _experiment()
    payload = asdict(experiment)
    payload["created_at"] = experiment.created_at.isoformat()
    path = tmp_path / "experiment.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    assert _evaluation_experiment_from_file(path) == experiment


def test_evaluation_experiment_json_rejects_unknown_fields(tmp_path):
    path = tmp_path / "experiment.json"
    path.write_text('{"experiment_id":"x","unexpected":"private-context"}', encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported fields"):
        _evaluation_experiment_from_file(path)


def test_evaluation_experiment_json_rejects_duplicate_keys(tmp_path):
    path = tmp_path / "experiment.json"
    path.write_text('{"experiment_id":"first","experiment_id":"second"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Duplicate JSON key"):
        _evaluation_experiment_from_file(path)



def test_evaluation_cli_parser_exposes_paired_decision_report():
    evaluate = _build_parser().parse_args([
        "evaluation", "experiments", "evaluate", "exp-1", "--variant", "candidate",
    ])
    assert evaluate.evaluation_action == "evaluate"
    assert evaluate.experiment_id == "exp-1"
    assert evaluate.comparison_variant == "candidate"



def test_evaluation_cli_parser_exposes_run_uncertainty_and_promotion_lifecycle():
    runs = _build_parser().parse_args(["evaluation", "experiments", "runs", "exp-1"])
    assert runs.evaluation_action == "runs"

    uncertainty = _build_parser().parse_args([
        "evaluation", "experiments", "uncertainty", "exp-1",
        "--variant", "candidate", "--iterations", "1000",
    ])
    assert uncertainty.iterations == 1000
    assert uncertainty.comparison_variant == "candidate"

    promote = _build_parser().parse_args([
        "evaluation", "experiments", "promote", "exp-1",
        "--decision-id", "decision-" + "a" * 32,
        "--variant", "candidate", "--confirm",
    ])
    assert promote.confirm is True

    rollback = _build_parser().parse_args([
        "evaluation", "experiments", "rollback", "exp-1",
        "promotion-" + "b" * 32, "--reason", "Regression", "--confirm",
    ])
    assert rollback.confirm is True



def test_evaluation_cli_parser_exposes_human_review_retrieval():
    reviews = _build_parser().parse_args([
        "evaluation", "experiments", "reviews", "exp-1",
        "--run-id", "run-1", "--limit", "20",
    ])
    assert reviews.evaluation_action == "reviews"
    assert reviews.run_id == "run-1"
    assert reviews.limit == 20



def test_evaluation_experiment_json_rehydrates_fixture_fingerprint_pairs(tmp_path):
    payload = asdict(_experiment())
    payload["created_at"] = payload["created_at"].isoformat()
    payload["fixture_fingerprints"] = [["fixture-a", "c" * 64]]
    path = tmp_path / "experiment.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    loaded = _evaluation_experiment_from_file(path)
    assert loaded.fixture_fingerprints == (("fixture-a", "c" * 64),)



def test_evaluation_cli_parser_requires_confirmation_for_human_review_capture(tmp_path):
    criteria_file = tmp_path / "criteria.json"
    criteria_file.write_text("[]", encoding="utf-8")
    args = _build_parser().parse_args([
        "evaluation", "experiments", "review", "exp-1", "run-1",
        "--criteria-file", str(criteria_file),
        "--confirm",
    ])
    assert args.evaluation_action == "review"
    assert args.confirm is True
    assert args.run_id == "run-1"



def test_evaluation_cli_parser_exposes_explicit_human_quality_source():
    compare = _build_parser().parse_args([
        "evaluation", "experiments", "compare", "exp-1",
        "--quality-source", "latest-human",
    ])
    evaluate = _build_parser().parse_args([
        "evaluation", "experiments", "evaluate", "exp-1",
        "--quality-source", "latest-human",
    ])
    uncertainty = _build_parser().parse_args([
        "evaluation", "experiments", "uncertainty", "exp-1",
        "--quality-source", "latest-human",
    ])
    assert compare.quality_source == "latest-human"
    assert evaluate.quality_source == "latest-human"
    assert uncertainty.quality_source == "latest-human"



def test_evaluation_cli_parser_exposes_offline_fixture_fingerprinting(tmp_path):
    args = _build_parser().parse_args([
        "evaluation", "fixtures", "fingerprints", "--directory", str(tmp_path),
    ])
    assert args.evaluation_group == "fixtures"
    assert args.fixture_action == "fingerprints"
    assert args.directory == tmp_path



def test_evaluation_cli_parser_exposes_real_native_harness_run():
    args = _build_parser().parse_args([
        "evaluation", "experiments", "run", "exp-1",
        "--fixtures", "fixtures",
        "--routes", "routes.json",
        "--runs-per-workload", "2",
        "--timeout", "900",
    ])
    assert args.evaluation_action == "run"
    assert str(args.fixtures) == "fixtures"
    assert str(args.routes) == "routes.json"
    assert args.runs_per_workload == 2
    assert args.timeout == 900



def test_evaluation_cli_parser_exposes_offline_route_fingerprinting():
    args = _build_parser().parse_args([
        "evaluation", "routes", "fingerprints", "--routes", "routes.json",
    ])
    assert args.evaluation_group == "routes"
    assert args.route_action == "fingerprints"
    assert str(args.routes) == "routes.json"



def test_evaluation_cli_parser_exposes_evidence_gated_routing_feedback():
    args = _build_parser().parse_args([
        "evaluation", "experiments", "feedback", "exp-1",
        "--variant", "candidate", "--routes", "routes.json",
        "--quality-source", "latest-human", "--minimum-samples", "8",
    ])
    assert args.evaluation_action == "feedback"
    assert args.variant == "candidate"
    assert str(args.routes) == "routes.json"
    assert args.quality_source == "latest-human"
    assert args.minimum_samples == 8



def test_evaluation_cli_parser_exposes_native_attempt_inspection_and_reconciliation():
    inspect_args = _build_parser().parse_args([
        "evaluation", "experiments", "native-attempt", "exp-1", "run-1",
    ])
    reconcile_args = _build_parser().parse_args([
        "evaluation", "experiments", "reconcile-run", "exp-1", "run-1", "--confirm",
    ])
    assert inspect_args.evaluation_action == "native-attempt"
    assert inspect_args.run_id == "run-1"
    assert reconcile_args.evaluation_action == "reconcile-run"
    assert reconcile_args.confirm is True



def test_evaluation_cli_parser_exposes_explicit_routing_activation_and_feedback_export():
    feedback = _build_parser().parse_args([
        "evaluation", "experiments", "feedback", "exp-1",
        "--variant", "candidate", "--routes", "routes.json",
        "--write-profile", "candidate-profile.json",
    ])
    promote = _build_parser().parse_args([
        "evaluation", "experiments", "promote", "exp-1",
        "--decision-id", "decision-" + "a" * 32,
        "--variant", "candidate", "--activate-routing",
        "--profile-file", "candidate-profile.json", "--confirm",
    ])
    assert str(feedback.write_profile) == "candidate-profile.json"
    assert promote.activate_routing is True
    assert str(promote.profile_file) == "candidate-profile.json"


def test_task_prepare_parser_requires_explicit_promoted_route_opt_in():
    args = _build_parser().parse_args([
        "task", "prepare", "task-1", "--approved-by", "operator",
        "--use-promoted-routes",
    ])
    assert args.use_promoted_routes is True


def test_human_review_cli_does_not_accept_spoofed_reviewer_identity(tmp_path):
    criteria_file = tmp_path / "criteria.json"
    criteria_file.write_text("[]", encoding="utf-8")
    with pytest.raises(SystemExit):
        _build_parser().parse_args([
            "evaluation", "experiments", "review", "exp-1", "run-1",
            "--reviewer-id", "someone-else",
            "--criteria-file", str(criteria_file),
            "--confirm",
        ])
