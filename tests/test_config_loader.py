import json
from pathlib import Path

import pytest

from core.config.loader import (
    ConfigError,
    load_config,
    load_json,
    validate_config,
)


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples" / "project-configs"


def test_load_valid_project_config():
    config = load_config(
        EXAMPLES / "sample-project" / ".frankenstein" / "project.yaml",
        "project",
    )
    assert isinstance(config, dict)
    assert config["schema_version"] == 1


def test_load_valid_roles_config():
    config = load_config(
        EXAMPLES / "secondary-project" / ".frankenstein" / "roles.yaml",
        "roles",
    )
    assert isinstance(config, dict)
    assert config["schema_version"] == 2


def test_missing_file_raises_config_error(tmp_path):
    with pytest.raises(ConfigError, match="Cannot read configuration"):
        load_json(tmp_path / "missing.json")


def test_malformed_json_raises_config_error(tmp_path):
    path = tmp_path / "broken.json"
    path.write_text('{"invalid": ', encoding="utf-8")

    with pytest.raises(ConfigError, match="Invalid JSON"):
        load_json(path)


def test_non_object_json_is_rejected(tmp_path):
    path = tmp_path / "array.json"
    path.write_text("[]", encoding="utf-8")

    with pytest.raises(ConfigError, match="must contain a JSON/YAML object"):
        load_json(path)


def test_unknown_config_type_is_rejected():
    with pytest.raises(ConfigError, match="Unknown configuration type"):
        validate_config({}, "unknown")


def test_schema_violation_reports_source_and_details():
    with pytest.raises(ConfigError) as exc_info:
        validate_config(
            {"invalid": True},
            "project",
            source="test-project.json",
        )

    message = str(exc_info.value)
    assert "test-project.json" in message
    assert "Invalid project configuration" in message

def test_load_valid_yaml_project_config(tmp_path):
    path = tmp_path / "project.yaml"
    path.write_text(
        """
schema_version: 1
id: test-project
name: Test Project
project_type: python
""",
        encoding="utf-8",
    )

    config = load_config(path, "project")

    assert config["id"] == "test-project"


def test_malformed_yaml_raises_config_error(tmp_path):
    path = tmp_path / "broken.yaml"
    path.write_text("schema_version: [", encoding="utf-8")

    with pytest.raises(ConfigError, match="Invalid YAML"):
        load_config(path, "project")


def test_non_object_yaml_is_rejected(tmp_path):
    path = tmp_path / "array.yaml"
    path.write_text("- one\n- two\n", encoding="utf-8")

    with pytest.raises(ConfigError, match="must contain"):
        load_config(path, "project")


def test_yaml_schema_violation_is_rejected(tmp_path):
    path = tmp_path / "invalid.yaml"
    path.write_text(
        """
schema_version: 1
id: invalid
name: Invalid
project_type: unsupported
""",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="Invalid project configuration"):
        load_config(path, "project")
