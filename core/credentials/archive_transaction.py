"""Validated metadata for crash-safe credential audit archival transactions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import re
import uuid


_HASH = re.compile(r"^[a-f0-9]{64}$")
_FILENAME = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_STAGES = {
    "prepared",
    "index_replaced",
    "active_replaced",
    "committed",
}


class CredentialAuditArchiveTransactionError(ValueError):
    """Raised when an archival transaction journal is invalid."""


def _validate_filename(value: str, field: str) -> None:
    if (
        not isinstance(value, str)
        or not _FILENAME.fullmatch(value)
        or value in {".", ".."}
    ):
        raise CredentialAuditArchiveTransactionError(
            f"Invalid transaction {field}."
        )


def _validate_hash(value: str | None, field: str, *, optional=False) -> None:
    if optional and value is None:
        return
    if not isinstance(value, str) or not _HASH.fullmatch(value):
        raise CredentialAuditArchiveTransactionError(
            f"Invalid transaction {field}."
        )


def _validate_timestamp(value: str) -> None:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise CredentialAuditArchiveTransactionError(
            "Invalid transaction timestamp."
        )
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise CredentialAuditArchiveTransactionError(
            "Invalid transaction timestamp."
        ) from None
    if parsed.utcoffset() is None:
        raise CredentialAuditArchiveTransactionError(
            "Invalid transaction timestamp."
        )


@dataclass(frozen=True)
class CredentialAuditArchiveTransaction:
    transaction_id: str
    scope: str
    owner_id: str | None
    created_at: str
    stage: str

    segment_filename: str
    segment_sha256: str

    old_active_exists: bool
    old_active_sha256: str | None
    new_active_sha256: str

    old_index_exists: bool
    old_index_sha256: str | None
    new_index_sha256: str

    staged_active_filename: str
    staged_index_filename: str
    backup_active_filename: str
    backup_index_filename: str

    journal_sha256: str

    def __post_init__(self):
        try:
            parsed = uuid.UUID(self.transaction_id)
        except (ValueError, TypeError, AttributeError):
            raise CredentialAuditArchiveTransactionError(
                "Invalid transaction ID."
            ) from None
        if str(parsed) != self.transaction_id:
            raise CredentialAuditArchiveTransactionError(
                "Transaction ID must be canonical."
            )

        if self.scope not in {"user-global", "project"}:
            raise CredentialAuditArchiveTransactionError(
                "Invalid transaction scope."
            )
        if self.scope == "user-global" and self.owner_id is not None:
            raise CredentialAuditArchiveTransactionError(
                "Global transaction cannot have an owner."
            )
        if self.scope == "project" and (
            not isinstance(self.owner_id, str)
            or not self.owner_id.strip()
            or len(self.owner_id) > 256
        ):
            raise CredentialAuditArchiveTransactionError(
                "Project transaction requires an owner."
            )

        _validate_timestamp(self.created_at)

        if self.stage not in _STAGES:
            raise CredentialAuditArchiveTransactionError(
                "Invalid transaction stage."
            )

        for field in (
            "segment_filename",
            "staged_active_filename",
            "staged_index_filename",
            "backup_active_filename",
            "backup_index_filename",
        ):
            _validate_filename(getattr(self, field), field)

        for field in (
            "segment_sha256",
            "new_active_sha256",
            "new_index_sha256",
        ):
            _validate_hash(getattr(self, field), field)

        if type(self.old_active_exists) is not bool:
            raise CredentialAuditArchiveTransactionError(
                "Invalid old active-log existence flag."
            )
        if type(self.old_index_exists) is not bool:
            raise CredentialAuditArchiveTransactionError(
                "Invalid old index existence flag."
            )

        _validate_hash(
            self.old_active_sha256,
            "old active-log digest",
            optional=not self.old_active_exists,
        )
        _validate_hash(
            self.old_index_sha256,
            "old index digest",
            optional=not self.old_index_exists,
        )

        if not self.old_active_exists and self.old_active_sha256 is not None:
            raise CredentialAuditArchiveTransactionError(
                "Absent old active log cannot have a digest."
            )
        if not self.old_index_exists and self.old_index_sha256 is not None:
            raise CredentialAuditArchiveTransactionError(
                "Absent old index cannot have a digest."
            )

        _validate_hash(self.journal_sha256, "journal digest")
        expected = hashlib.sha256(self.canonical_bytes()).hexdigest()
        if self.journal_sha256 != expected:
            raise CredentialAuditArchiveTransactionError(
                "Transaction journal digest mismatch."
            )

    def payload(self) -> dict:
        return {
            "schema_version": 1,
            "transaction_id": self.transaction_id,
            "scope": self.scope,
            "owner_id": self.owner_id,
            "created_at": self.created_at,
            "stage": self.stage,
            "segment_filename": self.segment_filename,
            "segment_sha256": self.segment_sha256,
            "old_active_exists": self.old_active_exists,
            "old_active_sha256": self.old_active_sha256,
            "new_active_sha256": self.new_active_sha256,
            "old_index_exists": self.old_index_exists,
            "old_index_sha256": self.old_index_sha256,
            "new_index_sha256": self.new_index_sha256,
            "staged_active_filename": self.staged_active_filename,
            "staged_index_filename": self.staged_index_filename,
            "backup_active_filename": self.backup_active_filename,
            "backup_index_filename": self.backup_index_filename,
        }

    def canonical_bytes(self) -> bytes:
        return json.dumps(
            self.payload(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        ).encode("utf-8")

    def to_dict(self) -> dict:
        return {
            **self.payload(),
            "journal_sha256": self.journal_sha256,
        }

    def to_json(self) -> str:
        return json.dumps(
            self.to_dict(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
        )

    @classmethod
    def create(cls, **values):
        values = dict(values)
        values["journal_sha256"] = "0" * 64
        temporary = cls.__new__(cls)
        for name, value in values.items():
            object.__setattr__(temporary, name, value)

        digest = hashlib.sha256(temporary.canonical_bytes()).hexdigest()
        values["journal_sha256"] = digest
        return cls(**values)

    @classmethod
    def from_dict(cls, data: dict):
        expected = {
            "schema_version",
            "transaction_id",
            "scope",
            "owner_id",
            "created_at",
            "stage",
            "segment_filename",
            "segment_sha256",
            "old_active_exists",
            "old_active_sha256",
            "new_active_sha256",
            "old_index_exists",
            "old_index_sha256",
            "new_index_sha256",
            "staged_active_filename",
            "staged_index_filename",
            "backup_active_filename",
            "backup_index_filename",
            "journal_sha256",
        }
        if not isinstance(data, dict) or set(data) != expected:
            raise CredentialAuditArchiveTransactionError(
                "Invalid transaction journal fields."
            )
        if type(data["schema_version"]) is not int or data["schema_version"] != 1:
            raise CredentialAuditArchiveTransactionError(
                "Unsupported transaction journal version."
            )

        values = {
            key: value
            for key, value in data.items()
            if key != "schema_version"
        }
        try:
            return cls(**values)
        except CredentialAuditArchiveTransactionError:
            raise
        except Exception:
            raise CredentialAuditArchiveTransactionError(
                "Invalid transaction journal."
            ) from None

    @classmethod
    def from_json(cls, raw: bytes):
        if not isinstance(raw, bytes):
            raise CredentialAuditArchiveTransactionError(
                "Transaction journal must be bytes."
            )

        def reject_duplicates(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate JSON key.")
                result[key] = value
            return result

        try:
            data = json.loads(
                raw.decode("utf-8"),
                object_pairs_hook=reject_duplicates,
            )
        except Exception:
            raise CredentialAuditArchiveTransactionError(
                "Malformed transaction journal."
            ) from None
        return cls.from_dict(data)
