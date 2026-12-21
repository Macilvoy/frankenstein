"""Explicit, bounded artifact contracts for native harness adapters."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Protocol

MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
MAX_ARTIFACTS_PER_EXECUTION = 100
MAX_ARTIFACT_TOTAL_BYTES = 200 * 1024 * 1024
_ARTIFACT_ID = re.compile(r"[a-f0-9]{64}\Z")
_SHA256 = re.compile(r"[a-f0-9]{64}\Z")
_MEDIA_TYPE = re.compile(r"[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+\Z")
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


@dataclass(frozen=True, slots=True)
class HarnessArtifact:
    """Verified artifact metadata; never contains a native filesystem path."""

    artifact_id: str
    name: str
    media_type: str
    size_bytes: int
    sha256: str

    def __post_init__(self) -> None:
        if not isinstance(self.artifact_id, str) or not _ARTIFACT_ID.fullmatch(self.artifact_id):
            raise ValueError("Artifact ID must be a SHA-256 hex identifier.")
        if (
            not isinstance(self.name, str) or not self.name.strip()
            or self.name in {".", ".."} or len(self.name) > 255
            or any(char in self.name for char in '<>:"/\\|?*')
            or any(ord(char) < 32 for char in self.name)
            or self.name.endswith((".", " "))
            or self.name.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES
        ):
            raise ValueError("Artifact name must be a safe single filename.")
        if (
            not isinstance(self.media_type, str)
            or len(self.media_type) > 127
            or not _MEDIA_TYPE.fullmatch(self.media_type)
        ):
            raise ValueError("Artifact media type is invalid.")
        if not isinstance(self.sha256, str) or not _SHA256.fullmatch(self.sha256):
            raise ValueError("Artifact content hash must be SHA-256 hex.")
        if (
            isinstance(self.size_bytes, bool) or not isinstance(self.size_bytes, int)
            or not 0 <= self.size_bytes <= MAX_ARTIFACT_BYTES
        ):
            raise ValueError("Artifact size is outside the allowed limit.")
        expected_id = hashlib.sha256(
            self.name.encode("utf-8") + b"\0" + self.sha256.encode("ascii")
        ).hexdigest()
        if self.artifact_id != expected_id:
            raise ValueError("Artifact ID does not match its filename and content hash.")

    @classmethod
    def identify(cls, name: str, media_type: str, size_bytes: int, sha256: str) -> "HarnessArtifact":
        artifact_id = hashlib.sha256(
            name.encode("utf-8") + b"\0" + sha256.encode("ascii")
        ).hexdigest()
        return cls(artifact_id, name, media_type, size_bytes, sha256)


@dataclass(frozen=True, slots=True)
class ArtifactRedactionResult:
    """Bytes returned by a trusted artifact redactor with explicit verification."""

    content: bytes
    verified: bool

    def __post_init__(self) -> None:
        if not isinstance(self.content, bytes):
            raise TypeError("Redacted artifact content must be bytes.")
        if not isinstance(self.verified, bool):
            raise TypeError("Artifact redaction verification must be a boolean.")


class HarnessArtifactSource(Protocol):
    """Optional adapter capability for listing and reading verified artifacts."""

    def list_artifacts(self, execution_id: str) -> tuple[HarnessArtifact, ...]:
        ...

    def read_artifact(self, execution_id: str, artifact_id: str) -> bytes:
        ...


class HarnessArtifactRedactor(Protocol):
    """Trusted adapter capability that removes managed secrets from artifact bytes."""

    def redact_artifact(
        self, artifact: HarnessArtifact, content: bytes
    ) -> ArtifactRedactionResult:
        ...


def validate_artifact_content(artifact: HarnessArtifact, content: bytes) -> bytes:
    """Verify an adapter payload against its declared bounded metadata."""
    if not isinstance(artifact, HarnessArtifact):
        raise TypeError("artifact must be a HarnessArtifact")
    if not isinstance(content, bytes):
        raise TypeError("Artifact content must be bytes.")
    if len(content) != artifact.size_bytes or len(content) > MAX_ARTIFACT_BYTES:
        raise ValueError("Artifact content size does not match its declaration.")
    if hashlib.sha256(content).hexdigest() != artifact.sha256:
        raise ValueError("Artifact content hash does not match its declaration.")
    return content


def redact_and_validate_artifact(
    artifact: HarnessArtifact,
    content: bytes,
    redactor: HarnessArtifactRedactor,
    *,
    secret_redactor=None,
) -> tuple[HarnessArtifact, bytes]:
    """Return newly identified bytes only after explicit artifact redaction.

    Text-output redactors are intentionally not accepted here. Binary formats
    require a format-aware implementation that can verify the resulting bytes.
    Missing, failed, or unverified redaction is a hard failure.
    """
    validate_artifact_content(artifact, content)
    if secret_redactor is not None:
        # Credential-aware generic scrubbing is deliberately restricted to
        # strict UTF-8 plain text. Structured/binary formats need a dedicated
        # format-aware implementation and are rejected for credentialed runs.
        if artifact.media_type != "text/plain":
            raise ValueError(
                "Credentialed artifact is not a supported plain-text format."
            )
        try:
            text_content = content.decode("utf-8", errors="strict")
            content = secret_redactor.redact_text(text_content).encode("utf-8")
        except (UnicodeDecodeError, UnicodeEncodeError):
            raise ValueError(
                "Credentialed plain-text artifact is not valid UTF-8."
            ) from None
        artifact = HarnessArtifact.identify(
            artifact.name,
            artifact.media_type,
            len(content),
            hashlib.sha256(content).hexdigest(),
        )
    redact = getattr(redactor, "redact_artifact", None)
    if not callable(redact):
        raise TypeError("Artifact redactor must provide redact_artifact.")
    result = redact(artifact, content)
    if not isinstance(result, ArtifactRedactionResult) or result.verified is not True:
        raise ValueError("Artifact redaction was not explicitly verified.")
    if len(result.content) > MAX_ARTIFACT_BYTES:
        raise ValueError("Redacted artifact exceeds the allowed size.")
    safe_content = result.content
    safe_artifact = HarnessArtifact.identify(
        artifact.name,
        artifact.media_type,
        len(safe_content),
        hashlib.sha256(safe_content).hexdigest(),
    )
    validate_artifact_content(safe_artifact, safe_content)
    return safe_artifact, safe_content
