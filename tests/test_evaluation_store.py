from dataclasses import asdict, replace
from datetime import datetime, timezone
from hashlib import sha256
import json

import pytest

from core.evaluation.contracts import EvaluationExperiment, TaskEvaluationMetrics
from core.evaluation.decision import EvaluationDecision, EvaluationDecisionPolicy
from core.evaluation.live_executor import EvaluationRoute
from core.evaluation.quality import (
    AcceptanceCriterionResult,
    create_human_quality_assessment,
)
from core.evaluation.store import (
    EvaluationExperimentNotFound,
    EvaluationRecordConflict,
    PostgresEvaluationStore,
)
from core.orchestrator.database import DatabaseRuntime, DatabaseSettings


class _Cursor:
    def __init__(self, responses=()):
        self.responses = list(responses)
        self.calls = []
        self.rowcount = 1

    def execute(self, sql, params=None):
        self.calls.append((" ".join(sql.split()), params))

    def fetchone(self):
        return self.responses.pop(0)

    def fetchall(self):
        rows = self.responses
        self.responses = []
        return rows


class _CursorContext:
    def __init__(self, cursor):
        self.cursor = cursor

    def __enter__(self):
        return self.cursor

    def __exit__(self, *args):
        return False


class _Connection:
    def __init__(self, cursor):
        self.cursor_value = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return _CursorContext(self.cursor_value)


class _Factory:
    def __init__(self):
        self.responses = []
        self.calls = []
        self.cursors = []

    def __call__(self, settings, *, purpose):
        self.calls.append(purpose)
        cursor = _Cursor(self.responses.pop(0))
        self.cursors.append(cursor)
        return _Connection(cursor)


def _store():
    factory = _Factory()
    database = DatabaseRuntime(
        DatabaseSettings(
            backend="postgresql", schema="public", connection_profile="pg0",
        ),
        factory,
    )
    return PostgresEvaluationStore(database), factory


def _experiment(**overrides):
    values = dict(
        experiment_id="store-experiment",
        objective="Compare controlled variants",
        hypothesis="Candidate improves quality",
        baseline_variant="baseline",
        comparison_variants=("candidate",),
        variant_fingerprints=(("baseline", "a" * 64), ("candidate", "b" * 64)),
        variable_under_test="routing_policy",
        control_conditions=("same workload",),
        workload_versions=(("workload-a", "v1"),),
        metric_names=("quality_score", "duration_ms"),
        success_criteria=("quality does not regress",),
        regression_criteria=("duration does not increase materially",),
        max_runs=4,
        rollback_strategy="restore baseline",
        created_at=datetime.now(timezone.utc),
    )
    values.update(overrides)
    return EvaluationExperiment(**values)


def _sample(variant="baseline", run_id="run-1"):
    return TaskEvaluationMetrics(
        task_id="task-a",
        run_id=run_id,
        workload_id="workload-a",
        dataset_version="v1",
        variant=variant,
        outcome="succeeded",
        measured_at=datetime.now(timezone.utc),
        execution_mode="local",
        duration_ms=100,
        quality_score=0.9,
    )


def _experiment_json(experiment):
    value = asdict(experiment)
    value["created_at"] = experiment.created_at.isoformat()
    return value


def _sample_json(sample):
    value = asdict(sample)
    value["measured_at"] = sample.measured_at.isoformat()
    if sample.quality_assessed_at is not None:
        value["quality_assessed_at"] = sample.quality_assessed_at.isoformat()
    return value


def test_store_persists_immutable_experiment_metadata():
    store, factory = _store()
    experiment = _experiment()
    factory.responses.append([(experiment.experiment_id,)])

    assert store.create_experiment(experiment) == experiment
    assert factory.calls == ["orchestration"]


def test_store_rehydrates_experiment_and_metrics():
    store, factory = _store()
    experiment = _experiment()
    sample = _sample()
    factory.responses.extend([
        [(_experiment_json(experiment),)],
        [(_experiment_json(experiment),), (0,), (sample.run_id,), (sample.run_id,)],
    ])

    assert store.get_experiment(experiment.experiment_id) == experiment
    assert store.record_sample(experiment.experiment_id, sample) == sample
    assert factory.calls == ["orchestration"] * 2


def test_store_rejects_samples_outside_pinned_workload_or_variant():
    store, factory = _store()
    experiment = _experiment()
    wrong = _sample(variant="unlisted")
    factory.responses.append([(_experiment_json(experiment),)])

    with pytest.raises(ValueError, match="variant"):
        store.record_sample(experiment.experiment_id, wrong)
    assert len(factory.calls) == 1


def test_store_enforces_run_budget_and_duplicate_run_ids():
    store, factory = _store()
    experiment = _experiment(max_runs=1)
    sample = _sample()
    factory.responses.append([(_experiment_json(experiment),), (1,)])

    with pytest.raises(EvaluationRecordConflict, match="max_runs"):
        store.record_sample(experiment.experiment_id, sample)


def test_store_reports_missing_experiment():
    store, factory = _store()
    factory.responses.append([None])
    with pytest.raises(EvaluationExperimentNotFound):
        store.get_experiment("missing")



def test_store_rejects_unpinned_dataset_revision_before_insert():
    store, factory = _store()
    experiment = _experiment()
    sample = _sample()
    sample = TaskEvaluationMetrics(
        task_id=sample.task_id, run_id=sample.run_id,
        workload_id=sample.workload_id, dataset_version="v2",
        variant=sample.variant, outcome=sample.outcome,
        measured_at=sample.measured_at, execution_mode=sample.execution_mode,
        duration_ms=sample.duration_ms, quality_score=sample.quality_score,
    )
    factory.responses.append([(_experiment_json(experiment),)])
    with pytest.raises(ValueError, match="workload version"):
        store.record_sample(experiment.experiment_id, sample)


def test_store_retrieves_and_reconstructs_metric_samples():
    store, factory = _store()
    experiment = _experiment()
    sample = _sample()
    factory.responses.extend([
        [(_experiment_json(experiment),)],
        [(_sample_json(sample),)],
    ])
    assert store.list_samples(experiment.experiment_id) == (sample,)


def test_store_rejects_duplicate_run_id():
    store, factory = _store()
    experiment = _experiment()
    sample = _sample()
    factory.responses.append([
        (_experiment_json(experiment),), (0,), None,
    ])
    with pytest.raises(EvaluationRecordConflict, match="run identifier"):
        store.record_sample(experiment.experiment_id, sample)



def test_store_persists_decision_policy_and_reason_array():
    store, factory = _store()
    experiment = _experiment()
    decision = EvaluationDecision("accepted", 4, ("quality improved",))
    policy = EvaluationDecisionPolicy(min_paired_samples=4)
    factory.responses.append([
        (_experiment_json(experiment),),
        (0, 0, None, 0, None),
    ])

    decision_id = store.record_decision(
        experiment.experiment_id,
        comparison_variant="candidate",
        decision=decision,
        policy=policy,
        snapshot_marker=(0, 0, None, 0, None),
    )
    assert decision_id.startswith("decision-")
    _, params = factory.cursors[-1].calls[-1]
    assert json.loads(params[5]) == {**asdict(policy), "quality_source": "deterministic"}
    assert json.loads(params[6]) == ["quality improved"]
    assert factory.calls == ["orchestration"]


def test_store_promotion_requires_persisted_accepted_decision_and_pinned_fingerprint():
    store, factory = _store()
    experiment = _experiment()
    factory.responses.append([
        (_experiment_json(experiment),),
        ("accepted", datetime.now(timezone.utc)),
        (0,),
        (0,),
        (0,),
        None,
    ])
    promotion_id = store.promote_variant(
        experiment.experiment_id,
        decision_id="decision-" + "a" * 32,
        variant="candidate",
        target_fingerprint="b" * 64,
        previous_fingerprint="a" * 64,
    )
    assert promotion_id.startswith("promotion-")

    store, factory = _store()
    factory.responses.append([
        (_experiment_json(experiment),),
        ("rejected",),
    ])
    with pytest.raises(EvaluationRecordConflict, match="accepted decision"):
        store.promote_variant(
            experiment.experiment_id,
            decision_id="decision-" + "c" * 32,
            variant="candidate",
            target_fingerprint="b" * 64,
        )



def test_store_reserves_and_completes_a_run_as_one_durable_lifecycle():
    store, factory = _store()
    experiment = _experiment()
    sample = _sample(variant="candidate", run_id="run-lifecycle")
    factory.responses.extend([
        [(_experiment_json(experiment),), (0,)],
        [(
            sample.task_id, sample.workload_id, sample.dataset_version,
            sample.variant, "running",
        )],
    ])

    store.begin_run(
        experiment.experiment_id,
        run_id=sample.run_id,
        task_id=sample.task_id,
        workload_id=sample.workload_id,
        dataset_version=sample.dataset_version,
        variant=sample.variant,
    )
    assert store.complete_run(experiment.experiment_id, sample) == sample
    assert len(factory.calls) == 2
    assert all(purpose == "orchestration" for purpose in factory.calls)


def test_store_marks_only_running_runs_failed():
    store, factory = _store()
    factory.responses.append([])
    assert store.fail_run(
        "store-experiment", "run-1", failure_category="executor_error",
    ) is True
    assert "state = 'running'" in factory.cursors[-1].calls[0][0]



def test_store_persists_human_review_only_for_matching_completed_sample():
    store, factory = _store()
    experiment = _experiment()
    sample = _sample()
    from core.evaluation.contracts import EvaluationWorkload
    workload = EvaluationWorkload(
        workload_id="workload-a", category="coding", expected_outcome="reviewed",
        acceptance_criteria=("Tests pass",),
        evaluation_method="human_review", privacy_classification="local_metadata",
        dataset_version="v1",
    )
    assessment = create_human_quality_assessment(
        workload, sample, reviewer_id="reviewer-1",
        criteria=(AcceptanceCriterionResult("Tests pass", True, "review:evidence"),),
    )
    factory.responses.append([
        (_experiment_json(experiment),),
        (_sample_json(sample),),
        ("review-" + "a" * 32,),
    ])
    review_id = store.record_quality_review(
        experiment.experiment_id, workload, assessment,
    )
    assert review_id.startswith("review-")
    assert factory.cursors[-1].calls[-1][0].startswith("INSERT INTO")



def test_store_rehydrates_quality_review_provenance_timestamps():
    store, factory = _store()
    experiment = _experiment()
    sample = replace(
        _sample(),
        quality_evaluator_id="human:reviewer-1",
        quality_evidence_references=("review:evidence-1",),
        quality_assessed_at=datetime.now(timezone.utc),
    )
    factory.responses.extend([
        [(_experiment_json(experiment),)],
        [(_sample_json(sample),)],
    ])
    assert store.list_samples(experiment.experiment_id) == (sample,)



def test_store_latest_human_quality_source_overlays_latest_review_without_mutating_sample():
    store, factory = _store()
    experiment = _experiment()
    sample = _sample()
    reviewed_at = datetime.now(timezone.utc)
    criteria = [
        {"criterion": "Tests pass", "passed": True, "evidence_reference": "review:evidence-1"},
        {"criterion": "No unrelated changes", "passed": False, "evidence_reference": None},
    ]
    factory.responses.extend([
        [(_experiment_json(experiment),)],
        [(_sample_json(sample), "reviewer-1", reviewed_at, criteria, ["review:evidence-1"], 0.5)],
    ])
    reviewed = store.list_samples(
        experiment.experiment_id, quality_source="latest-human",
    )
    assert reviewed[0].quality_score == 0.5
    assert reviewed[0].acceptance_criteria_total == 2
    assert reviewed[0].acceptance_criteria_passed == 1
    assert reviewed[0].quality_evaluator_id == "human:reviewer-1"
    assert reviewed[0].quality_evidence_references == ("review:evidence-1",)
    assert reviewed[0].quality_assessed_at == reviewed_at


def test_store_latest_human_quality_source_keeps_unreviewed_scores_unknown():
    store, factory = _store()
    experiment = _experiment()
    sample = _sample()
    factory.responses.extend([
        [(_experiment_json(experiment),)],
        [( _sample_json(sample), None, None, None, None, None)],
    ])
    reviewed = store.list_samples(
        experiment.experiment_id, quality_source="latest-human",
    )
    assert reviewed[0].quality_score is None
    assert reviewed[0].quality_evaluator_id is None



def test_store_rejects_decision_when_evaluation_snapshot_changed():
    store, factory = _store()
    experiment = _experiment()
    decision = EvaluationDecision("accepted", 4, ("quality improved",))
    policy = EvaluationDecisionPolicy(min_paired_samples=4)
    factory.responses.append([
        (_experiment_json(experiment),),
        (1, 0, datetime.now(timezone.utc), 0, None),
    ])
    with pytest.raises(EvaluationRecordConflict, match="data changed"):
        store.record_decision(
            experiment.experiment_id,
            comparison_variant="candidate",
            decision=decision,
            policy=policy,
            snapshot_marker=(0, 0, None, 0, None),
        )



def test_store_reconciles_abandoned_run_and_marks_native_attempt_interrupted():
    store, factory = _store()
    factory.responses.append([
        ("running",),
        ("running", {"dispatch_state": "started", "harness_execution_id": "native-1"}),
    ])
    assert store.reconcile_interrupted_run("store-experiment", "run-1") is True
    calls = factory.cursors[0].calls
    assert len(calls) == 4
    assert "SET status = 'interrupted'" in calls[2][0]
    assert "operator_reconciled" in calls[2][0]
    assert "SET state = 'failed'" in calls[3][0]
    assert calls[3][1][-1] == "run-1"


def test_store_does_not_reconcile_a_terminal_run_again():
    store, factory = _store()
    factory.responses.append([("failed",)])
    assert store.reconcile_interrupted_run("store-experiment", "run-1") is False
    assert len(factory.cursors[0].calls) == 1



def test_store_activates_only_a_route_profile_pinned_to_an_accepted_decision():
    store, factory = _store()
    route = EvaluationRoute("hermes", "local/model")
    experiment = replace(
        _experiment(),
        variant_fingerprints=(("baseline", "a" * 64), ("candidate", route.fingerprint)),
    )
    decision_id = "decision-" + "d" * 32
    baseline_samples = tuple(
        replace(_sample(variant="baseline", run_id=f"baseline-{index}"), task_id=f"task-{index}", estimated_cost_usd=0.01)
        for index in range(5)
    )
    samples = tuple(
        replace(_sample(variant="candidate", run_id=f"candidate-{index}"), task_id=f"task-{index}", estimated_cost_usd=0.01)
        for index in range(5)
    )
    evidence_digest = sha256("\n".join(sorted(item.run_id for item in samples)).encode("utf-8")).hexdigest()
    profile = {
        "harness_id": route.harness_id,
        "model_id": route.model_id,
        "execution_mode": route.execution_mode,
        "estimated_cost_usd_per_run": route.estimated_cost_usd_per_run,
        "route_fingerprint": route.fingerprint,
        "quality_score": 0.9,
        "latency_seconds": 0.1,
        "estimated_cost": 0.01,
        "local": True,
        "metadata": {
            "evaluation_decision_id": decision_id,
            "paired_sample_count": "5",
            "sample_count": "5",
            "quality_source": "deterministic",
            "evidence_run_ids_sha256": evidence_digest,
        },
    }
    factory.responses.extend([
        [(_experiment_json(experiment),)],
        [(_experiment_json(experiment),)],
        [(_sample_json(item),) for item in baseline_samples + samples],
        [
            (_experiment_json(experiment),),
            ("accepted", datetime.now(timezone.utc), 5, {"quality_source": "deterministic"}),
            (0,), (0,), (0,), None, (0,),
        ],
    ])
    promotion_id = store.promote_variant(
        experiment.experiment_id,
        decision_id=decision_id,
        variant="candidate",
        target_fingerprint=route.fingerprint,
        previous_fingerprint="a" * 64,
        routing_profile=profile,
    )
    assert promotion_id.startswith("promotion-")
    insert_sql, params = factory.cursors[3].calls[-1]
    assert "routing_profile" in insert_sql
    assert json.loads(params[6]) == profile


def test_store_rejects_routing_activation_when_profile_fingerprint_drifts():
    store, factory = _store()
    route = EvaluationRoute("hermes", "local/model")
    experiment = replace(
        _experiment(),
        variant_fingerprints=(("baseline", "a" * 64), ("candidate", route.fingerprint)),
    )
    profile = {
        "harness_id": route.harness_id, "model_id": route.model_id,
        "execution_mode": "local", "estimated_cost_usd_per_run": None,
        "route_fingerprint": "f" * 64,
        "quality_score": 0.9, "latency_seconds": 0.1, "estimated_cost": 0.01,
        "local": True,
        "metadata": {
            "evaluation_decision_id": "decision-" + "d" * 32,
            "paired_sample_count": "5", "sample_count": "5",
            "evidence_run_ids_sha256": "e" * 64,
        },
    }
    with pytest.raises(ValueError, match="route fingerprint"):
        store.promote_variant(
            experiment.experiment_id,
            decision_id="decision-" + "d" * 32,
            variant="candidate",
            target_fingerprint=route.fingerprint,
            routing_profile=profile,
        )
    assert factory.calls == []


def test_store_lists_only_active_routing_profiles():
    store, factory = _store()
    profile = {
        "harness_id": "hermes", "model_id": "local/model",
        "execution_mode": "local", "estimated_cost_usd_per_run": None,
        "route_fingerprint": "a" * 64,
        "quality_score": 0.9, "latency_seconds": 0.1, "estimated_cost": 0.01,
        "local": True, "metadata": {},
    }
    factory.responses.append([(json.dumps(profile),)])
    assert store.list_active_routing_profiles() == (profile,)


def test_store_lists_decision_history_with_policy_and_reasons():
    store, factory = _store()
    experiment = _experiment()
    created = datetime.now(timezone.utc)
    factory.responses.extend([
        [(_experiment_json(experiment),)],
        [("decision-" + "a" * 32, "candidate", "accepted", 4,
          {"min_paired_samples": 4}, ["quality improved"], created)],
    ])

    decisions = store.list_decisions(experiment.experiment_id, limit=25)

    assert decisions[0]["status"] == "accepted"
    assert decisions[0]["paired_sample_count"] == 4
    assert decisions[0]["policy"]["min_paired_samples"] == 4
    assert decisions[0]["reasons"] == ["quality improved"]
    assert factory.calls == ["orchestration", "orchestration"]


def test_store_lists_promotion_and_rollback_audit_without_route_secrets():
    store, factory = _store()
    experiment = _experiment()
    created = datetime.now(timezone.utc)
    factory.responses.extend([
        [(_experiment_json(experiment),)],
        [("promotion-" + "b" * 32, "decision-" + "a" * 32, "candidate",
          "rolled_back", "b" * 64, "a" * 64, "Regression detected",
          created, created, {"harness_id": "hermes", "model_id": "model-a"})],
    ])

    promotions = store.list_promotions(experiment.experiment_id, limit=25)

    assert promotions[0]["state"] == "rolled_back"
    assert promotions[0]["rollback_reason"] == "Regression detected"
    assert promotions[0]["routing_profile"]["harness_id"] == "hermes"
    assert factory.calls == ["orchestration", "orchestration"]
