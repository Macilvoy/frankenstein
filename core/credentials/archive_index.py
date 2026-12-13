"""Read-only validation and serialization of the credential audit archive index."""

from dataclasses import dataclass
import json

from core.credentials.archive import (
    CredentialAuditArchiveError,
    CredentialAuditArchiveSegment,
)


class CredentialAuditArchiveIndexError(ValueError):
    """Raised when the archive index is malformed or inconsistent."""


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON key.")
        result[key] = value
    return result


@dataclass(frozen=True)
class CredentialAuditArchiveIndex:
    segments: tuple[CredentialAuditArchiveSegment, ...] = ()

    def __post_init__(self):
        if not isinstance(self.segments, tuple):
            raise CredentialAuditArchiveIndexError("Segments must be a tuple.")

        previous = None
        for expected_sequence, segment in enumerate(self.segments, start=1):
            if not isinstance(segment, CredentialAuditArchiveSegment):
                raise CredentialAuditArchiveIndexError("Invalid archive segment.")

            if segment.sequence != expected_sequence:
                raise CredentialAuditArchiveIndexError("Archive sequence is discontinuous.")

            if previous is None:
                if (
                    segment.previous_segment_sha256 is not None
                    or segment.previous_metadata_hash is not None
                    or segment.predecessor_event_hash is not None
                ):
                    raise CredentialAuditArchiveIndexError(
                        "First archive segment cannot have predecessors."
                    )
            else:
                if segment.scope != previous.scope or segment.owner_id != previous.owner_id:
                    raise CredentialAuditArchiveIndexError(
                        "Archive segments have inconsistent scope."
                    )
                if segment.previous_segment_sha256 != previous.segment_sha256:
                    raise CredentialAuditArchiveIndexError(
                        "Archive segment content chain is broken."
                    )
                if segment.previous_metadata_hash != previous.metadata_hash:
                    raise CredentialAuditArchiveIndexError(
                        "Archive metadata chain is broken."
                    )
                if segment.predecessor_event_hash != previous.last_event_hash:
                    raise CredentialAuditArchiveIndexError(
                        "Archived event chain is broken between segments."
                    )

            previous = segment

    @classmethod
    def from_jsonl(cls, raw: bytes, *, scope: str, owner_id: str | None = None):
        if not isinstance(raw, bytes):
            raise CredentialAuditArchiveIndexError("Index content must be bytes.")

        if not raw:
            return cls()

        if not raw.endswith(b"\n"):
            raise CredentialAuditArchiveIndexError("Archive index has an incomplete trailing record.")

        segments = []
        for line_number, line in enumerate(raw.splitlines(), start=1):
            if not line:
                raise CredentialAuditArchiveIndexError(
                    f"Archive index contains an empty record at line {line_number}."
                )
            try:
                data = json.loads(
                    line.decode("utf-8"),
                    object_pairs_hook=_reject_duplicate_keys,
                )
                segment = CredentialAuditArchiveSegment.from_dict(data)
            except CredentialAuditArchiveError:
                raise CredentialAuditArchiveIndexError(
                    f"Invalid archive metadata at line {line_number}."
                ) from None
            except Exception:
                raise CredentialAuditArchiveIndexError(
                    f"Malformed archive index record at line {line_number}."
                ) from None

            if segment.scope != scope or segment.owner_id != owner_id:
                raise CredentialAuditArchiveIndexError(
                    f"Archive scope mismatch at line {line_number}."
                )
            segments.append(segment)

        try:
            return cls(tuple(segments))
        except CredentialAuditArchiveIndexError:
            raise

    def to_jsonl(self) -> bytes:
        return b"".join(
            segment.to_json().encode("utf-8") + b"\n"
            for segment in self.segments
        )
