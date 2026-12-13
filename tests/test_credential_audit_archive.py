import dataclasses
from datetime import datetime, timezone
import hashlib
import uuid

import pytest

from core.credentials.audit import create_audit_event
from core.credentials.archive import (
    CredentialAuditArchiveError,
    create_archive_segment_metadata,
)


def make_events():
    first = create_audit_event(
        event_type="credential.initialized",
        credential_id="openai",
        scope="user-global",
        actor_type="human",
        actor_id="user-1",
        outcome="success",
    )
    second = create_audit_event(
        event_type="credential.rotated",
        credential_id="openai",
        scope="user-global",
        actor_type="human",
        actor_id="user-1",
        outcome="success",
        previous_hash=first.event_hash,
    )
    return first, second


def make_metadata(**overrides):
    events = make_events()
    values = {
        "sequence": 1,
        "scope": "user-global",
        "owner_id": None,
        "created_at": datetime(2026, 12, 13, tzinfo=timezone.utc),
        "events": events,
        "segment_bytes": b"original audit records",
    }
    values.update(overrides)
    return create_archive_segment_metadata(**values)


def test_archive_metadata_creation_and_hash():
    metadata = make_metadata()
    assert metadata.event_count == 2
    assert metadata.first_event_hash != metadata.last_event_hash
    assert metadata.segment_sha256 == hashlib.sha256(b"original audit records").hexdigest()
    assert len(metadata.metadata_hash) == 64


def test_archive_metadata_is_immutable():
    metadata = make_metadata()
    with pytest.raises(dataclasses.FrozenInstanceError):
        metadata.sequence = 2


def test_archive_metadata_serialization_round_trip():
    metadata = make_metadata()
    assert metadata.to_dict()["schema_version"] == 1
    assert metadata.to_json()


def test_archive_metadata_rejects_modified_hash():
    metadata = make_metadata()
    with pytest.raises(CredentialAuditArchiveError):
        dataclasses.replace(metadata, metadata_hash="0" * 64)


def test_archive_metadata_requires_contiguous_events():
    first, second = make_events()
    unrelated = create_audit_event(
        event_type="credential.revoked",
        credential_id="openai",
        scope="user-global",
        actor_type="human",
        actor_id="user-1",
        outcome="success",
    )
    with pytest.raises(CredentialAuditArchiveError):
        make_metadata(events=(first, unrelated))


def test_archive_metadata_requires_consistent_scope():
    first, _ = make_events()
    project_event = create_audit_event(
        event_type="credential.initialized",
        credential_id="openai",
        scope="project",
        owner_id="project-1",
        actor_type="human",
        actor_id="user-1",
        outcome="success",
    )
    with pytest.raises(CredentialAuditArchiveError):
        make_metadata(events=(first, project_event))


def test_archive_metadata_rejects_empty_segments():
    with pytest.raises(CredentialAuditArchiveError):
        make_metadata(events=())


def test_archive_metadata_checks_segment_predecessor():
    metadata = make_metadata(
        sequence=2,
        previous_segment_sha256="a" * 64,
        previous_metadata_hash="b" * 64,
    )
    assert metadata.sequence == 2
    assert metadata.previous_metadata_hash == "b" * 64


def test_later_archive_segment_requires_metadata_predecessor():
    with pytest.raises(CredentialAuditArchiveError):
        make_metadata(sequence=2, previous_segment_sha256="a" * 64)


def test_first_archive_segment_rejects_metadata_predecessor():
    with pytest.raises(CredentialAuditArchiveError):
        make_metadata(previous_metadata_hash="b" * 64)
