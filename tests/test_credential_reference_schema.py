import copy

import pytest
from jsonschema import Draft202012Validator

from core.config.loader import ConfigError, validate_config


VALID_REFERENCES = {
    "schema_version": 1,
    "credentials": {
        "openai": {
            "scope": "project",
            "provider": "env",
            "key": "OPENAI_API_KEY",
            "type": "api_key",
            "metadata": {
                "description": "OpenAI API credential",
                "tags": ["llm", "production"],
            },
        },
        "github": {
            "scope": "user-global",
            "provider": "os_credential_store",
            "key": "frankenstein/github",
            "type": "access_token",
        },
    },
}


def test_valid_credential_references():
    validate_config(VALID_REFERENCES, "credential-references")


def test_empty_credential_registry_is_valid():
    validate_config(
        {"schema_version": 1, "credentials": {}},
        "credential-references",
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scope", "global"),
        ("scope", "other-project"),
        ("provider", "shell"),
        ("provider", "plaintext_file"),
        ("key", ""),
        ("type", ""),
    ],
)
def test_invalid_reference_fields_are_rejected(field, value):
    data = copy.deepcopy(VALID_REFERENCES)
    data["credentials"]["openai"][field] = value

    with pytest.raises(ConfigError):
        validate_config(data, "credential-references")


def test_invalid_logical_credential_id_is_rejected():
    data = copy.deepcopy(VALID_REFERENCES)
    data["credentials"]["../outside"] = data["credentials"].pop("openai")

    with pytest.raises(ConfigError):
        validate_config(data, "credential-references")


@pytest.mark.parametrize("field", ["value", "secret", "password", "inline_value"])
def test_inline_secret_fields_are_rejected(field):
    data = copy.deepcopy(VALID_REFERENCES)
    data["credentials"]["openai"][field] = "must-not-be-stored"

    with pytest.raises(ConfigError):
        validate_config(data, "credential-references")


def test_unknown_reference_fields_are_rejected():
    data = copy.deepcopy(VALID_REFERENCES)
    data["credentials"]["openai"]["shell_command"] = "printenv"

    with pytest.raises(ConfigError):
        validate_config(data, "credential-references")


def test_unknown_metadata_fields_are_rejected():
    data = copy.deepcopy(VALID_REFERENCES)
    data["credentials"]["openai"]["metadata"]["secret"] = "forbidden"

    with pytest.raises(ConfigError):
        validate_config(data, "credential-references")


def test_invalid_expiration_timestamp_is_rejected():
    data = copy.deepcopy(VALID_REFERENCES)
    data["credentials"]["openai"]["metadata"] = {
        "expires_at": "not-a-timestamp"
    }

    with pytest.raises(ConfigError):
        validate_config(data, "credential-references")


def test_unknown_top_level_fields_are_rejected():
    data = copy.deepcopy(VALID_REFERENCES)
    data["secret"] = "forbidden"

    with pytest.raises(ConfigError):
        validate_config(data, "credential-references")


def test_valid_rotation_metadata_is_accepted():
    data = copy.deepcopy(VALID_REFERENCES)
    data["credentials"]["openai"]["metadata"]["rotation"] = {
        "policy": "manual",
        "reminder_days": 30,
        "interval_days": 90,
        "last_rotated_at": "2030-01-01T00:00:00Z",
    }
    validate_config(data, "credential-references")


@pytest.mark.parametrize(
    "rotation",
    [
        {"policy": "automatic"},
        {"policy": "manual", "reminder_days": -1},
        {"policy": "manual", "interval_days": 0,
         "last_rotated_at": "2030-01-01T00:00:00Z"},
        {"policy": "manual", "interval_days": 90},
        {"policy": "manual",
         "last_rotated_at": "2030-01-01T00:00:00Z"},
        {"policy": "manual", "interval_days": 90,
         "last_rotated_at": "not-a-timestamp"},
        {"policy": "manual", "unknown": "value"},
    ],
)
def test_invalid_rotation_metadata_is_rejected(rotation):
    data = copy.deepcopy(VALID_REFERENCES)
    data["credentials"]["openai"]["metadata"]["rotation"] = rotation

    with pytest.raises(ConfigError):
        validate_config(data, "credential-references")
