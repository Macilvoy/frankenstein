from __future__ import annotations

import json

import pytest

from core.orchestrator.planning_config import (
    PlanningConfigurationError,
    load_planning_configuration,
)


def test_loads_explicit_roles_and_measured_routing_profiles(tmp_path):
    path = tmp_path / "planning.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "required_context_tokens": 4096,
        "roles": [{
            "id": "coder",
            "capabilities": ["coding"],
            "task_types": ["implementation"],
            "priority": 5,
        }],
        "routing_profiles": [{
            "harness_id": "codex",
            "model_id": "model-a",
            "quality_score": 0.82,
            "latency_seconds": 4.5,
            "estimated_cost": 0.0,
            "local": True,
        }],
    }), encoding="utf-8")

    roles, profiles, context_tokens = load_planning_configuration(path)

    assert roles[0].id == "coder"
    assert roles[0].capabilities == frozenset({"coding"})
    assert profiles[0].quality_score == 0.82
    assert profiles[0].latency_seconds == 4.5
    assert profiles[0].estimated_cost == 0.0
    assert context_tokens == 4096


@pytest.mark.parametrize("document", [
    '{"schema_version":1,"roles":[],"roles":[],"routing_profiles":[]}',
    '{"schema_version":1,"roles":[],"routing_profiles":[],"unknown":true}',
    '{"schema_version":1,"roles":[{"id":"coder","capabilities":[]}],"routing_profiles":[{"harness_id":"h","model_id":"m","quality_score":NaN,"latency_seconds":1,"estimated_cost":0,"local":true}]}',
])
def test_rejects_duplicate_unknown_and_non_finite_configuration(tmp_path, document):
    path = tmp_path / "planning.json"
    path.write_text(document, encoding="utf-8")

    with pytest.raises(PlanningConfigurationError):
        load_planning_configuration(path)


def test_requires_explicit_routing_measurements_and_role_configuration(tmp_path):
    path = tmp_path / "planning.json"
    path.write_text(
        '{"schema_version":1,"roles":[],"routing_profiles":[]}',
        encoding="utf-8",
    )

    with pytest.raises(PlanningConfigurationError, match="No roles configured"):
        load_planning_configuration(path)


def test_rejects_duplicate_target_profiles(tmp_path):
    profile = {
        "harness_id": "codex",
        "model_id": "model-a",
        "quality_score": 0.8,
        "latency_seconds": 1,
        "estimated_cost": 0,
        "local": True,
    }
    path = tmp_path / "planning.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "roles": [{"id": "coder", "capabilities": ["coding"]}],
        "routing_profiles": [profile, profile],
    }), encoding="utf-8")

    with pytest.raises(PlanningConfigurationError, match="duplicates"):
        load_planning_configuration(path)
