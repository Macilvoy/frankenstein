import copy
import uuid

import pytest

from core.config.loader import ConfigError, validate_config


VALID_ARCHIVE = {
    "schema_version": 1,
    "archive_id": str(uuid.uuid4()),
    "sequence": 1,
    "scope": "user-global",
    "owner_id": None,
    "created_at": "2026-12-13T00:00:00Z",
    "event_count": 2,
    "first_event_timestamp": "2026-12-12T20:00:00Z",
    "last_event_timestamp": "2026-12-12T21:00:00Z",
    "first_event_id": str(uuid.uuid4()),
    "last_event_id": str(uuid.uuid4()),
    "predecessor_event_hash": None,
    "first_event_hash": "a" * 64,
    "last_event_hash": "b" * 64,
    "segment_sha256": "c" * 64,
    "previous_segment_sha256": None,
    "previous_metadata_hash": None,
    "metadata_hash": "d" * 64,
}


def test_valid_archive_metadata_schema():
    validate_config(VALID_ARCHIVE, "credential-audit-archive")


def test_valid_project_archive_metadata_schema():
    data = copy.deepcopy(VALID_ARCHIVE)
    data["scope"] = "project"
    data["owner_id"] = "project-123"
    validate_config(data, "credential-audit-archive")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("schema_version", 2),
        ("sequence", 0),
        ("event_count", 0),
        ("scope", "task"),
        ("archive_id", "invalid"),
        ("created_at", "not-a-date"),
        ("segment_sha256", "invalid"),
        ("metadata_hash", "invalid"),
    ],
)
def test_invalid_archive_metadata_is_rejected(field, value):
    data = copy.deepcopy(VALID_ARCHIVE)
    data[field] = value
    with pytest.raises(ConfigError):
        validate_config(data, "credential-audit-archive")


def test_archive_metadata_rejects_unknown_sensitive_fields():
    data = copy.deepcopy(VALID_ARCHIVE)
    data["credential_value"] = "must-not-be-stored"
    with pytest.raises(ConfigError):
        validate_config(data, "credential-audit-archive")


def test_archive_metadata_rejects_missing_fields():
    data = copy.deepcopy(VALID_ARCHIVE)
    del data["segment_sha256"]
    with pytest.raises(ConfigError):
        validate_config(data, "credential-audit-archive")
