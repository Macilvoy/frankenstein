import dataclasses
import json

import pytest

from core.credentials.archive import create_archive_segment_metadata
from core.credentials.archive_index import (
    CredentialAuditArchiveIndex,
    CredentialAuditArchiveIndexError,
)
from core.credentials.audit import create_audit_event


def make_events(previous_hash=None):
    first = create_audit_event(
        event_type="credential.initialized",
        credential_id="openai",
        scope="user-global",
        actor_type="human",
        actor_id="user-1",
        outcome="success",
        previous_hash=previous_hash,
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


def make_segment(sequence=1, previous=None):
    events = make_events(previous.last_event_hash if previous else None)
    segment_bytes = b"".join(
        event.to_json().encode("utf-8") + b"\\n"
        for event in events
    )
    return create_archive_segment_metadata(
        sequence=sequence,
        scope="user-global",
        owner_id=None,
        created_at=__import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ),
        events=events,
        segment_bytes=segment_bytes,
        previous_segment_sha256=previous.segment_sha256 if previous else None,
        previous_metadata_hash=previous.metadata_hash if previous else None,
    )


def rehashed_segment(segment, **changes):
    from core.credentials.archive import CredentialAuditArchiveSegment

    payload = segment.payload()
    payload.update(changes)
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    payload["metadata_hash"] = __import__("hashlib").sha256(
        canonical
    ).hexdigest()
    return CredentialAuditArchiveSegment.from_dict(payload)


def test_empty_index_round_trip():
    index = CredentialAuditArchiveIndex()
    assert index.to_jsonl() == b""
    assert CredentialAuditArchiveIndex.from_jsonl(
        b"", scope="user-global"
    ) == index


def test_single_segment_round_trip():
    segment = make_segment()
    index = CredentialAuditArchiveIndex((segment,))
    loaded = CredentialAuditArchiveIndex.from_jsonl(
        index.to_jsonl(), scope="user-global"
    )
    assert loaded == index


def test_multiple_segments_preserve_all_chains():
    first = make_segment()
    second = make_segment(sequence=2, previous=first)
    index = CredentialAuditArchiveIndex((first, second))
    loaded = CredentialAuditArchiveIndex.from_jsonl(
        index.to_jsonl(), scope="user-global"
    )
    assert loaded.segments == (first, second)


def test_rejects_sequence_gap():
    first = make_segment()
    second = make_segment(sequence=3, previous=first)
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex((first, second))


def test_rejects_segment_digest_mismatch():
    first = make_segment()
    second = make_segment(sequence=2, previous=first)
    altered = rehashed_segment(
        second,
        previous_segment_sha256="0" * 64,
    )
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex((first, altered))


def test_rejects_metadata_predecessor_mismatch():
    first = make_segment()
    second = make_segment(sequence=2, previous=first)
    altered = rehashed_segment(
        second,
        previous_metadata_hash="0" * 64,
    )
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex((first, altered))


def test_rejects_event_predecessor_mismatch():
    first = make_segment()
    second = make_segment(sequence=2, previous=first)
    altered = rehashed_segment(
        second,
        predecessor_event_hash="0" * 64,
    )
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex((first, altered))


def test_rejects_scope_mismatch():
    first = make_segment()
    project = create_archive_segment_metadata(
        sequence=2,
        scope="project",
        owner_id="project-1",
        created_at=__import__("datetime").datetime.now(
            __import__("datetime").timezone.utc
        ),
        events=(
            create_audit_event(
                event_type="credential.initialized",
                credential_id="openai",
                scope="project",
                owner_id="project-1",
                actor_type="human",
                actor_id="user-1",
                outcome="success",
            ),
        ),
        segment_bytes=b"project event\\n",
        previous_segment_sha256=first.segment_sha256,
        previous_metadata_hash=first.metadata_hash,
    )
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex((first, project))


def test_rejects_duplicate_json_keys():
    segment = make_segment()
    raw = segment.to_json().replace(
        '"sequence":1',
        '"sequence":1,"sequence":1',
    ).encode() + b"\\n"
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex.from_jsonl(raw, scope="user-global")


def test_rejects_incomplete_trailing_record():
    segment = make_segment()
    raw = segment.to_json().encode()
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex.from_jsonl(raw, scope="user-global")


def test_rejects_empty_record():
    segment = make_segment()
    raw = segment.to_json().encode() + b"\\n\\n"
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex.from_jsonl(raw, scope="user-global")


def test_rejects_scope_owner_mismatch():
    segment = make_segment()
    raw = CredentialAuditArchiveIndex((segment,)).to_jsonl()
    with pytest.raises(CredentialAuditArchiveIndexError):
        CredentialAuditArchiveIndex.from_jsonl(
            raw, scope="project", owner_id="project-1"
        )


def test_index_is_immutable():
    segment = make_segment()
    index = CredentialAuditArchiveIndex((segment,))
    with pytest.raises(dataclasses.FrozenInstanceError):
        index.segments = ()
