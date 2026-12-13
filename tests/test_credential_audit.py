import dataclasses
from datetime import datetime, timezone

import pytest

from core.credentials.audit import (
    CredentialAuditError,
    create_audit_event,
)


def make_event(**overrides):
    values = {
        "event_type": "credential.initialized",
        "credential_id": "openai",
        "scope": "user-global",
        "actor_type": "human",
        "actor_id": "user-1",
        "outcome": "success",
        "timestamp": datetime(2026, 12, 12, tzinfo=timezone.utc),
    }
    values.update(overrides)
    return create_audit_event(**values)


def test_event_creation_produces_valid_hash():
    event = make_event()
    assert len(event.event_hash) == 64
    assert event.event_hash == event.event_hash.lower()
    assert event.payload()["credential_id"] == "openai"


def test_same_event_inputs_produce_same_hash():
    timestamp = datetime(2026, 12, 12, tzinfo=timezone.utc)
    first = make_event(timestamp=timestamp, event_id="00000000-0000-0000-0000-000000000001")
    second = make_event(timestamp=timestamp, event_id="00000000-0000-0000-0000-000000000001")
    assert first.event_hash == second.event_hash


def test_previous_hash_links_events():
    first = make_event()
    second = make_event(previous_hash=first.event_hash)
    assert second.previous_hash == first.event_hash
    assert second.event_hash != first.event_hash


def test_event_is_immutable():
    event = make_event()
    with pytest.raises(dataclasses.FrozenInstanceError):
        event.outcome = "failure"


def test_serialization_round_trip_fields():
    event = make_event()
    data = event.to_dict()
    assert data["event_hash"] == event.event_hash
    assert data["schema_version"] == 1
    assert event.to_json()


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_type": "unknown.event"},
        {"credential_id": "../outside"},
        {"scope": "global"},
        {"actor_type": "unknown"},
        {"actor_id": ""},
        {"outcome": "maybe"},
        {"reason_code": "invalid reason"},
        {"previous_hash": "not-a-hash"},
        {"owner_id": "x" * 257},
    ],
)
def test_invalid_event_values_are_rejected(overrides):
    with pytest.raises(CredentialAuditError):
        make_event(**overrides)


def test_naive_timestamp_is_rejected():
    with pytest.raises(CredentialAuditError):
        make_event(timestamp=datetime(2026, 12, 12))


def test_non_utc_timestamp_is_normalized_to_utc():
    event = make_event(
        timestamp=datetime.fromisoformat("2026-12-12T22:00:00+02:00")
    )
    assert event.timestamp == "2026-12-12T20:00:00.000000Z"
