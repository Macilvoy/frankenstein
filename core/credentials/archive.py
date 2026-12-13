"""Immutable metadata for hash-verified credential audit archive segments."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import uuid


_HASH = re.compile(r"^[a-f0-9]{64}$")


class CredentialAuditArchiveError(ValueError):
    """Raised when archive metadata is invalid."""


def _valid_hash(value, field, *, optional=False):
    if optional and value is None:
        return
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise CredentialAuditArchiveError(f"Invalid {field}.")


def _valid_timestamp(value, field):
    if not isinstance(value, str) or not value.endswith("Z"):
        raise CredentialAuditArchiveError(f"Invalid {field}.")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise CredentialAuditArchiveError(f"Invalid {field}.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CredentialAuditArchiveError(f"Invalid {field}.")


@dataclass(frozen=True)
class CredentialAuditArchiveSegment:
    archive_id: str
    sequence: int
    scope: str
    owner_id: str | None
    created_at: str
    event_count: int
    first_event_timestamp: str
    last_event_timestamp: str
    first_event_id: str
    last_event_id: str
    predecessor_event_hash: str | None
    first_event_hash: str
    last_event_hash: str
    segment_sha256: str
    previous_segment_sha256: str | None
    previous_metadata_hash: str | None
    metadata_hash: str

    def __post_init__(self):
        try:
            parsed_id = uuid.UUID(self.archive_id)
        except (ValueError, TypeError, AttributeError):
            raise CredentialAuditArchiveError("Invalid archive ID.") from None
        if str(parsed_id) != self.archive_id:
            raise CredentialAuditArchiveError("Archive ID must be canonical.")

        if type(self.sequence) is not int or self.sequence < 1:
            raise CredentialAuditArchiveError("Invalid archive sequence.")
        if self.scope not in {"user-global", "project"}:
            raise CredentialAuditArchiveError("Invalid archive scope.")

        if self.scope == "user-global" and self.owner_id is not None:
            raise CredentialAuditArchiveError("Global archive cannot have an owner.")
        if self.scope == "project" and (
            not isinstance(self.owner_id, str) or not self.owner_id.strip()
            or len(self.owner_id) > 256
        ):
            raise CredentialAuditArchiveError("Project archive requires an owner.")

        for field in ("created_at", "first_event_timestamp", "last_event_timestamp"):
            _valid_timestamp(getattr(self, field), field)

        if type(self.event_count) is not int or self.event_count < 1:
            raise CredentialAuditArchiveError("Invalid archive event count.")

        for field in ("first_event_id", "last_event_id"):
            value = getattr(self, field)
            try:
                parsed = uuid.UUID(value)
            except (ValueError, TypeError, AttributeError):
                raise CredentialAuditArchiveError(f"Invalid {field}.") from None
            if str(parsed) != value:
                raise CredentialAuditArchiveError(f"Invalid {field}.")

        _valid_hash(self.predecessor_event_hash, "predecessor event hash", optional=True)
        _valid_hash(self.first_event_hash, "first event hash")
        _valid_hash(self.last_event_hash, "last event hash")
        _valid_hash(self.segment_sha256, "segment digest")
        _valid_hash(self.previous_segment_sha256, "previous segment digest", optional=True)
        _valid_hash(self.previous_metadata_hash, "previous metadata hash", optional=True)
        _valid_hash(self.metadata_hash, "metadata hash")

        if self.sequence == 1 and self.previous_segment_sha256 is not None:
            raise CredentialAuditArchiveError("First segment cannot have a predecessor digest.")
        if self.sequence > 1 and (
            self.previous_segment_sha256 is None
            or self.previous_metadata_hash is None
        ):
            raise CredentialAuditArchiveError("Later segments require predecessor digests.")
        if self.sequence == 1 and self.previous_metadata_hash is not None:
            raise CredentialAuditArchiveError("First segment cannot have a predecessor metadata hash.")

        if self.event_count == 1 and self.first_event_hash != self.last_event_hash:
            raise CredentialAuditArchiveError("Single-event segment hashes must match.")

        expected = hashlib.sha256(self.canonical_bytes()).hexdigest()
        if self.metadata_hash != expected:
            raise CredentialAuditArchiveError("Archive metadata hash mismatch.")

    def payload(self):
        return {
            "schema_version": 1,
            "archive_id": self.archive_id,
            "sequence": self.sequence,
            "scope": self.scope,
            "owner_id": self.owner_id,
            "created_at": self.created_at,
            "event_count": self.event_count,
            "first_event_timestamp": self.first_event_timestamp,
            "last_event_timestamp": self.last_event_timestamp,
            "first_event_id": self.first_event_id,
            "last_event_id": self.last_event_id,
            "predecessor_event_hash": self.predecessor_event_hash,
            "first_event_hash": self.first_event_hash,
            "last_event_hash": self.last_event_hash,
            "segment_sha256": self.segment_sha256,
            "previous_segment_sha256": self.previous_segment_sha256,
            "previous_metadata_hash": self.previous_metadata_hash,
        }

    def canonical_bytes(self):
        return json.dumps(
            self.payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")

    def to_dict(self):
        return {**self.payload(), "metadata_hash": self.metadata_hash}

    def to_json(self):
        return json.dumps(
            self.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict):
            raise CredentialAuditArchiveError("Archive metadata must be an object.")

        expected = {
            "schema_version",
            "archive_id",
            "sequence",
            "scope",
            "owner_id",
            "created_at",
            "event_count",
            "first_event_timestamp",
            "last_event_timestamp",
            "first_event_id",
            "last_event_id",
            "predecessor_event_hash",
            "first_event_hash",
            "last_event_hash",
            "segment_sha256",
            "previous_segment_sha256",
            "previous_metadata_hash",
            "metadata_hash",
        }
        if set(data) != expected or data.get("schema_version") != 1:
            raise CredentialAuditArchiveError("Invalid archive metadata fields.")

        values = {key: value for key, value in data.items() if key != "schema_version"}
        try:
            return cls(**values)
        except CredentialAuditArchiveError:
            raise
        except Exception:
            raise CredentialAuditArchiveError("Invalid archive metadata.") from None


def create_archive_segment_metadata(
    *,
    sequence,
    scope,
    owner_id,
    created_at,
    events,
    segment_bytes,
    previous_segment_sha256=None,
    previous_metadata_hash=None,
    archive_id=None,
):
    """Create metadata from an ordered, non-empty sequence of verified events."""
    events = tuple(events)
    if not events:
        raise CredentialAuditArchiveError("Archive segment cannot be empty.")
    if not isinstance(segment_bytes, bytes):
        raise CredentialAuditArchiveError("Segment content must be bytes.")

    first = events[0]
    last = events[-1]

    if any(event.scope != scope or event.owner_id != owner_id for event in events):
        raise CredentialAuditArchiveError("Archive events have inconsistent scope.")

    for previous, current in zip(events, events[1:]):
        if current.previous_hash != previous.event_hash:
            raise CredentialAuditArchiveError("Archive events are not a continuous chain.")

    if not isinstance(created_at, datetime) or created_at.tzinfo is None:
        raise CredentialAuditArchiveError("Creation time must be timezone-aware.")
    timestamp_text = created_at.astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")

    values = {
        "archive_id": str(archive_id or uuid.uuid4()),
        "sequence": sequence,
        "scope": scope,
        "owner_id": owner_id,
        "created_at": timestamp_text,
        "event_count": len(events),
        "first_event_timestamp": first.timestamp,
        "last_event_timestamp": last.timestamp,
        "first_event_id": first.event_id,
        "last_event_id": last.event_id,
        "predecessor_event_hash": first.previous_hash,
        "first_event_hash": first.event_hash,
        "last_event_hash": last.event_hash,
        "segment_sha256": hashlib.sha256(segment_bytes).hexdigest(),
        "previous_segment_sha256": previous_segment_sha256,
        "previous_metadata_hash": previous_metadata_hash,
    }
    canonical = json.dumps(
        {"schema_version": 1, **values},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    values["metadata_hash"] = hashlib.sha256(canonical).hexdigest()
    return CredentialAuditArchiveSegment(**values)
