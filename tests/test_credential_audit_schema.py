import copy
import uuid

import pytest

from core.config.loader import ConfigError, validate_config


VALID_EVENT = {
    "schema_version": 1,
    "event_id": str(uuid.uuid4()),
    "timestamp": "2026-12-12T20:00:00Z",
    "event_type": "credential.initialized",
    "credential_id": "openai",
    "scope": "user-global",
    "owner_id": None,
    "actor_type": "human",
    "actor_id": "user-1",
    "execution_id": "execution-1",
    "harness_id": "codex",
    "outcome": "success",
    "reason_code": None,
    "previous_hash": None,
    "event_hash": "a" * 64,
}


def test_valid_audit_event():
    validate_config(VALID_EVENT, "credential-audit-event")


def test_valid_project_event():
    data = copy.deepcopy(VALID_EVENT)
    data["scope"] = "project"
    data["owner_id"] = "project-123"
    validate_config(data, "credential-audit-event")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 2),
        ("event_type", "credential.unknown"),
        ("credential_id", "../outside"),
        ("scope", "global"),
        ("actor_type", "unknown"),
        ("outcome", "maybe"),
        ("timestamp", "not-a-timestamp"),
        ("previous_hash", "invalid"),
        ("event_hash", "invalid"),
    ],
)
def test_invalid_audit_event_fields_are_rejected(field, value):
    data = copy.deepcopy(VALID_EVENT)
    data[field] = value

    with pytest.raises(ConfigError):
        validate_config(data, "credential-audit-event")


@pytest.mark.parametrize(
    "field",
    [
        "secret",
        "password",
        "credential_value",
        "authorization_header",
        "raw_environment",
        "provider_response",
    ],
)
def test_sensitive_or_unknown_fields_are_rejected(field):
    data = copy.deepcopy(VALID_EVENT)
    data[field] = "must-not-be-stored"

    with pytest.raises(ConfigError):
        validate_config(data, "credential-audit-event")


def test_missing_required_field_is_rejected():
    data = copy.deepcopy(VALID_EVENT)
    del data["event_hash"]

    with pytest.raises(ConfigError):
        validate_config(data, "credential-audit-event")


def test_unknown_event_type_is_rejected():
    data = copy.deepcopy(VALID_EVENT)
    data["event_type"] = "arbitrary.event"

    with pytest.raises(ConfigError):
        validate_config(data, "credential-audit-event")


def test_non_utc_timestamp_is_rejected():
    data = copy.deepcopy(VALID_EVENT)
    data["timestamp"] = "2026-12-12T20:00:00+02:00"

    with pytest.raises(ConfigError):
        validate_config(data, "credential-audit-event")
