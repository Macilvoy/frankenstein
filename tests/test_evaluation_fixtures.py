from __future__ import annotations

import json

import pytest

from core.evaluation.contracts import EvaluationWorkload, TaskEvaluationMetrics
from core.evaluation.fixtures import (
    EvaluationFixture,
    EvaluationFixtureRegistry,
    FixtureEvaluationExecutor,
    load_evaluation_fixtures,
)


def _workload():
    return EvaluationWorkload(
        workload_id="fixture-workload",
        category="coding",
        expected_outcome="Validated fixture output",
        acceptance_criteria=("Tests pass",),
        evaluation_method="automated",
        privacy_classification="local_fixture",
        dataset_version="v1",
    )


def test_fixture_registry_pins_workload_and_selects_same_fixture_for_paired_variants():
    workload = _workload()
    fixtures = (
        EvaluationFixture("fixture-a", workload.workload_id, "v1", "Prompt A"),
        EvaluationFixture("fixture-b", workload.workload_id, "v1", "Prompt B"),
    )
    registry = EvaluationFixtureRegistry((workload,), fixtures)
    assert registry.select(workload, "same-task").fixture_id == registry.select(workload, "same-task").fixture_id
    assert registry.select(workload, "same-task").fingerprint in {
        fixture.fingerprint for fixture in fixtures
    }
    with pytest.raises(AttributeError):
        registry._fixtures = {}


def test_fixture_loader_reads_bounded_context_without_exposing_it_to_database(tmp_path):
    workload = _workload()
    (tmp_path / "context").mkdir()
    (tmp_path / "context" / "spec.md").write_text("private fixture context", encoding="utf-8")
    payload = {
        "fixture_id": "fixture-a",
        "workload_id": workload.workload_id,
        "dataset_version": "v1",
        "prompt": "Review the supplied isolated fixture.",
        "context_files": ["context/spec.md"],
    }
    (tmp_path / "fixture.json").write_text(json.dumps(payload), encoding="utf-8")

    registry = load_evaluation_fixtures(tmp_path, (workload,))
    fixture = registry.get("fixture-a")
    assert fixture.context_files == (("context/spec.md", "private fixture context"),)
    assert len(fixture.fingerprint) == 64


def test_fixture_loader_rejects_path_traversal_and_duplicate_json_keys(tmp_path):
    workload = _workload()
    payload = {
        "fixture_id": "fixture-a",
        "workload_id": workload.workload_id,
        "dataset_version": "v1",
        "prompt": "Prompt",
        "context_files": ["../outside.txt"],
    }
    (tmp_path / "bad.json").write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="remain inside"):
        load_evaluation_fixtures(tmp_path, (workload,))

    (tmp_path / "bad.json").write_text(
        '{"fixture_id":"a","fixture_id":"b","workload_id":"fixture-workload",'
        '"dataset_version":"v1","prompt":"x","context_files":[]}',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Duplicate"):
        load_evaluation_fixtures(tmp_path, (workload,))


def test_fixture_executor_binds_fixture_to_injected_harness_callback():
    workload = _workload()
    registry = EvaluationFixtureRegistry(
        (workload,),
        (EvaluationFixture("fixture-a", workload.workload_id, "v1", "Fixture prompt"),),
    )
    calls = []
    executor = FixtureEvaluationExecutor(
        registry,
        lambda fixture, variant, task_id, run_id: calls.append(
            (fixture.fixture_id, variant, task_id, run_id)
        ) or "execution-result",
    )
    assert executor(workload, "candidate", "task-1", "run-1") == "execution-result"
    assert calls == [("fixture-a", "candidate", "task-1", "run-1")]
    with pytest.raises(AttributeError):
        executor._executor = None
