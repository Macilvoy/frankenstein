import copy

import pytest

from core.config.loader import ConfigError, validate_config


VALID_REGISTRY = {
    "schema_version": 1,
    "projects": {
        "example": {
            "active_location_id": "c41c4ed0-46c7-4a2c-b52e-a32ec19c1d8f",
            "locations": [
                {
                    "location_id": "c41c4ed0-46c7-4a2c-b52e-a32ec19c1d8f",
                    "display_path": "C:/Projects/example",
                    "canonical_path": "C:/Projects/example",
                    "registered_at": "2026-12-11T17:00:00Z",
                    "last_verified_at": "2026-12-11T17:00:00Z",
                    "manifest_sha256": "a" * 64,
                }
            ],
        }
    },
}


def test_valid_project_registry():
    validate_config(VALID_REGISTRY, "project-registry")


def test_registry_allows_project_without_checkouts():
    registry = {
        "schema_version": 1,
        "projects": {
            "example": {
                "active_location_id": None,
                "locations": [],
            }
        },
    }

    validate_config(registry, "project-registry")


def test_invalid_location_uuid_is_rejected():
    registry = copy.deepcopy(VALID_REGISTRY)
    registry["projects"]["example"]["locations"][0]["location_id"] = "invalid"

    with pytest.raises(ConfigError):
        validate_config(registry, "project-registry")


def test_invalid_timestamp_is_rejected():
    registry = copy.deepcopy(VALID_REGISTRY)
    registry["projects"]["example"]["locations"][0]["registered_at"] = "not-a-date"

    with pytest.raises(ConfigError):
        validate_config(registry, "project-registry")


def test_invalid_manifest_hash_is_rejected():
    registry = copy.deepcopy(VALID_REGISTRY)
    registry["projects"]["example"]["locations"][0]["manifest_sha256"] = "invalid"

    with pytest.raises(ConfigError):
        validate_config(registry, "project-registry")


def test_invalid_project_id_is_rejected():
    registry = copy.deepcopy(VALID_REGISTRY)
    registry["projects"]["../outside"] = registry["projects"].pop("example")

    with pytest.raises(ConfigError):
        validate_config(registry, "project-registry")