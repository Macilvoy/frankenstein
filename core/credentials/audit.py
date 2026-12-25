"""Immutable credential audit events and canonical hash generation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import re
import uuid


class CredentialAuditError(ValueError):
    """Raised when an audit event is invalid."""


EVENT_TYPES = frozenset({
    "credential.initialized",
    "credential.validated",
    "credential.provider_checked",
    "credential.authentication_tested",
    "credential.resolved",
    "credential.authorization",
    "credential.operation_started",
    "credential.rotated",
    "credential.revoked",
    "credential.restored",
    "credential.provider_entry_deleted",
    "credential.reference_state_deleted",
    "credential.lifecycle_evaluated",
    "credential.lease_created",
    "credential.lease_invalidated",
    "credential.lease_closed",
    "credential.audit_integrity_failure",
    "credential.broker_operation",
})

SCOPES = frozenset({"user-global", "project", "task", "session"})
ACTOR_TYPES = frozenset({"human", "system", "agent", "harness"})
OUTCOMES = frozenset({"started", "success", "failure", "denied"})
ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
REASON_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{0,127}$")
HASH_PATTERN = re.compile(r"^[a-f0-9]{64}$")


def _validate_optional_text(value, field, max_length):
    if value is not None and (
        not isinstance(value, str)
        or not value
        or len(value) > max_length
        or any(ord(char) < 32 for char in value)
    ):
        raise CredentialAuditError(f"Invalid {field}.")


def _utc_timestamp(value):
    if not isinstance(value, datetime):
        raise CredentialAuditError("Timestamp must be a datetime.")

    if value.tzinfo is None or value.utcoffset() is None:
        raise CredentialAuditError("Timestamp must be timezone-aware.")

    return value.astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    ).replace("+00:00", "Z")


@dataclass(frozen=True)
class CredentialAuditEvent:
    event_id: str
    timestamp: str
    event_type: str
    credential_id: str
    scope: str
    owner_id: str | None
    actor_type: str
    actor_id: str
    execution_id: str | None
    harness_id: str | None
    outcome: str
    reason_code: str | None
    previous_hash: str | None
    event_hash: str

    def __post_init__(self):
        try:
            parsed_id = uuid.UUID(self.event_id)
        except (ValueError, TypeError, AttributeError):
            raise CredentialAuditError("Invalid event ID.") from None

        if str(parsed_id) != self.event_id:
            raise CredentialAuditError("Event ID must use canonical UUID format.")

        try:
            parsed_timestamp = datetime.fromisoformat(
                self.timestamp.replace("Z", "+00:00")
            )
        except (ValueError, TypeError, AttributeError):
            raise CredentialAuditError("Invalid timestamp.") from None

        if (
            parsed_timestamp.tzinfo is None
            or parsed_timestamp.utcoffset() is None
            or not self.timestamp.endswith("Z")
        ):
            raise CredentialAuditError("Timestamp must be UTC.")

        if self.event_type not in EVENT_TYPES:
            raise CredentialAuditError("Invalid event type.")

        if not isinstance(self.credential_id, str) or not ID_PATTERN.fullmatch(
            self.credential_id
        ):
            raise CredentialAuditError("Invalid credential ID.")

        if self.scope not in SCOPES:
            raise CredentialAuditError("Invalid scope.")

        if self.actor_type not in ACTOR_TYPES:
            raise CredentialAuditError("Invalid actor type.")

        _validate_optional_text(self.owner_id, "owner ID", 256)
        _validate_optional_text(self.execution_id, "execution ID", 256)
        _validate_optional_text(self.harness_id, "harness ID", 128)

        if not isinstance(self.actor_id, str) or not self.actor_id.strip():
            raise CredentialAuditError("Invalid actor ID.")
        if len(self.actor_id) > 256 or any(ord(c) < 32 for c in self.actor_id):
            raise CredentialAuditError("Invalid actor ID.")

        if self.outcome not in OUTCOMES:
            raise CredentialAuditError("Invalid outcome.")

        if self.reason_code is not None and (
            not isinstance(self.reason_code, str)
            or not REASON_PATTERN.fullmatch(self.reason_code)
        ):
            raise CredentialAuditError("Invalid reason code.")

        if self.previous_hash is not None and (
            not isinstance(self.previous_hash, str)
            or not HASH_PATTERN.fullmatch(self.previous_hash)
        ):
            raise CredentialAuditError("Invalid previous hash.")

        if not isinstance(self.event_hash, str) or not HASH_PATTERN.fullmatch(
            self.event_hash
        ):
            raise CredentialAuditError("Invalid event hash.")

    def payload(self):
        """Return the canonical event data excluding its computed hash."""
        return {
            "schema_version": 1,
            "event_id": self.event_id,
            "timestamp": self.timestamp,
            "event_type": self.event_type,
            "credential_id": self.credential_id,
            "scope": self.scope,
            "owner_id": self.owner_id,
            "actor_type": self.actor_type,
            "actor_id": self.actor_id,
            "execution_id": self.execution_id,
            "harness_id": self.harness_id,
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "previous_hash": self.previous_hash,
        }

    def canonical_bytes(self):
        return json.dumps(
            self.payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")

    def to_dict(self):
        return {
            **self.payload(),
            "event_hash": self.event_hash,
        }

    def to_json(self):
        return json.dumps(
            self.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )


def create_audit_event(
    *,
    event_type,
    credential_id,
    scope,
    actor_type,
    actor_id,
    outcome,
    owner_id=None,
    execution_id=None,
    harness_id=None,
    reason_code=None,
    previous_hash=None,
    timestamp=None,
    event_id=None,
):
    """Create an event and calculate its SHA-256 hash."""
    timestamp = timestamp or datetime.now(timezone.utc)
    timestamp_text = _utc_timestamp(timestamp)

    payload = {
        "schema_version": 1,
        "event_id": str(event_id or uuid.uuid4()),
        "timestamp": timestamp_text,
        "event_type": event_type,
        "credential_id": credential_id,
        "scope": scope,
        "owner_id": owner_id,
        "actor_type": actor_type,
        "actor_id": actor_id,
        "execution_id": execution_id,
        "harness_id": harness_id,
        "outcome": outcome,
        "reason_code": reason_code,
        "previous_hash": previous_hash,
    }

    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")

    event_hash = hashlib.sha256(canonical).hexdigest()

    return CredentialAuditEvent(
        **{key: value for key, value in payload.items() if key != "schema_version"},
        event_hash=event_hash,
    )
