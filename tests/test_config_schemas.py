import json
from pathlib import Path

import pytest
import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[1]
SCHEMAS = ROOT / "config" / "schemas"
EXAMPLES = ROOT / "docs" / "examples"


def load_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def load_yaml(path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def validate(schema_name, data_path):
    schema = load_json(SCHEMAS / schema_name)
    data = load_json(data_path) if data_path.suffix == ".json" else load_yaml(data_path)
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(data)


@pytest.mark.parametrize(
    ("schema_name", "relative_path"),
    [
        ("project.schema.json", "project-configs/sample-project/.frankenstein/project.yaml"),
        ("project.schema.json", "project-configs/secondary-project/.frankenstein/project.yaml"),
        ("roles.schema.json", "project-configs/sample-project/.frankenstein/roles.yaml"),
        ("roles.schema.json", "project-configs/secondary-project/.frankenstein/roles.yaml"),
        ("resource-lock.schema.json", "project-configs/sample-project/.frankenstein/resource-lock.yaml"),
        ("resource-lock.schema.json", "project-configs/secondary-project/.frankenstein/resource-lock.yaml"),
        ("resource.schema.json", "resources/python-development.resource.json"),
    ],
)
def test_example_configuration_validates(schema_name, relative_path):
    validate(schema_name, EXAMPLES / relative_path)


@pytest.mark.parametrize("schema_path", sorted(SCHEMAS.glob("*.json")))
def test_schema_definition_is_valid(schema_path):
    Draft202012Validator.check_schema(load_json(schema_path))


def test_project_rejects_unknown_project_type():
    schema = load_json(SCHEMAS / "project.schema.json")
    project = load_yaml(
        EXAMPLES / "project-configs" / "secondary-project" / ".frankenstein" / "project.yaml"
    )
    project["project_type"] = "unknown-project-type"

    with pytest.raises(Exception):
        Draft202012Validator(schema).validate(project)


def test_resource_rejects_invalid_version():
    schema = load_json(SCHEMAS / "resource.schema.json")
    resource = load_json(
        EXAMPLES / "resources" / "python-development.resource.json"
    )
    resource["version"] = "not-a-version"

    with pytest.raises(Exception):
        Draft202012Validator(schema).validate(resource)


def load_roles(project):
    return load_yaml(
        EXAMPLES / "project-configs" / project / ".frankenstein" / "roles.yaml"
    )


def test_orchestrator_can_delegate_to_permitted_roles():
    schema = load_json(SCHEMAS / "roles.schema.json")
    roles = load_roles("sample-project")

    Draft202012Validator(schema).validate(roles)

    orchestrator = roles["roles"]["orchestrator"]
    delegation = orchestrator["delegation"]

    assert delegation["enabled"] is True
    assert "executor" in delegation["allowed_roles"]
    assert "reviewer" in delegation["allowed_roles"]
    assert delegation["max_parallel"] >= 1
    assert delegation["require_approval"] is True


def test_executor_has_ordered_harness_candidates_and_fallback():
    roles = load_roles("secondary-project")
    harnesses = roles["roles"]["executor"]["harnesses"]

    assert len(harnesses) >= 2
    assert harnesses[0]["name"] == "codex"
    assert harnesses[1]["name"] == "omp"
    assert harnesses[0]["priority"] < harnesses[1]["priority"]
    assert harnesses[1]["fallback"] is True


def test_invalid_role_name_is_rejected():
    schema = load_json(SCHEMAS / "roles.schema.json")
    roles = load_roles("sample-project")
    roles["roles"]["unknown-role"] = {
        "harnesses": [{"name": "direct"}]
    }

    with pytest.raises(Exception):
        Draft202012Validator(schema).validate(roles)


def test_delegation_cannot_target_orchestrator():
    schema = load_json(SCHEMAS / "roles.schema.json")
    roles = load_roles("sample-project")
    roles["roles"]["orchestrator"]["delegation"]["allowed_roles"].append(
        "orchestrator"
    )

    with pytest.raises(Exception):
        Draft202012Validator(schema).validate(roles)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_parallel", 33),
        ("max_depth", 9),
    ],
)
def test_delegation_limits_are_enforced(field, value):
    schema = load_json(SCHEMAS / "roles.schema.json")
    roles = load_roles("sample-project")
    roles["roles"]["orchestrator"]["delegation"][field] = value

    with pytest.raises(Exception):
        Draft202012Validator(schema).validate(roles)
