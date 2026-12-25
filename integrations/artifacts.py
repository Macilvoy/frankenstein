"""Explicit, bounded artifact contracts for native harness adapters."""
from __future__ import annotations

import hashlib
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Protocol

from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException

MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
MAX_JSON_ARTIFACT_BYTES = 5 * 1024 * 1024
MAX_JSON_DEPTH = 64
MAX_JSON_NODES = 250_000
MAX_XML_ARTIFACT_BYTES = 5 * 1024 * 1024
MAX_XML_DEPTH = 64
MAX_XML_NODES = 250_000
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



def _reject_duplicate_json_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON artifact contains duplicate object keys.")
        result[key] = value
    return result


def _reject_json_constant(_value):
    raise ValueError("JSON artifact contains a non-finite number.")


def _redact_json_value(value, secret_redactor, *, depth, counter):
    counter[0] += 1
    if counter[0] > MAX_JSON_NODES or depth > MAX_JSON_DEPTH:
        raise ValueError("JSON artifact exceeds structural complexity limits.")
    if isinstance(value, str):
        redacted = secret_redactor.redact_text(value)
        if not isinstance(redacted, str):
            raise TypeError("Secret redactor returned a non-text JSON value.")
        return redacted
    if isinstance(value, list):
        return [
            _redact_json_value(
                item, secret_redactor, depth=depth + 1, counter=counter
            )
            for item in value
        ]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            counter[0] += 1
            if counter[0] > MAX_JSON_NODES:
                raise ValueError("JSON artifact exceeds structural complexity limits.")
            redacted_key = secret_redactor.redact_text(key)
            if not isinstance(redacted_key, str):
                raise TypeError("Secret redactor returned a non-text JSON key.")
            if redacted_key in result:
                raise ValueError("JSON key collision occurred during redaction.")
            result[redacted_key] = _redact_json_value(
                item, secret_redactor, depth=depth + 1, counter=counter
            )
        return result
    return value


def _redact_json_artifact(content: bytes, secret_redactor) -> bytes:
    if len(content) > MAX_JSON_ARTIFACT_BYTES:
        raise ValueError("JSON artifact exceeds the supported size limit.")
    try:
        source = content.decode("utf-8", errors="strict")
        value = json.loads(
            source,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_json_constant,
        )
        safe_value = _redact_json_value(
            value, secret_redactor, depth=0, counter=[0]
        )
        encoded = json.dumps(
            safe_value,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8", errors="strict")
    except (UnicodeDecodeError, UnicodeEncodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("JSON artifact is not valid supported UTF-8 JSON.") from None
    return encoded



def _redact_xml_text(value, secret_redactor):
    if value is None:
        return None
    redacted = secret_redactor.redact_text(value)
    if not isinstance(redacted, str):
        raise TypeError("Secret redactor returned a non-text XML value.")
    return redacted


def _redact_xml_artifact(content: bytes, secret_redactor) -> bytes:
    """Parse XML securely and redact all supported data-bearing text."""
    if len(content) > MAX_XML_ARTIFACT_BYTES:
        raise ValueError("XML artifact exceeds the supported size limit.")
    try:
        source = content.decode("utf-8", errors="strict")
        class _RejectXmlMisc(ET.TreeBuilder):
            def comment(self, text):
                raise ValueError("XML comments are unsupported.")

            def pi(self, target, text):
                raise ValueError("XML processing instructions are unsupported.")

        parser = DefusedET.DefusedXMLParser(
            target=_RejectXmlMisc(),
            forbid_dtd=True, forbid_entities=True, forbid_external=True,
        )
        parser.feed(source)
        root = parser.close()
        counter = [0]

        def visit(element, depth):
            counter[0] += 1
            if counter[0] > MAX_XML_NODES or depth > MAX_XML_DEPTH:
                raise ValueError("XML artifact exceeds structural complexity limits.")
            if not isinstance(element.tag, str):
                raise ValueError("XML comments and processing instructions are unsupported.")
            if _redact_xml_text(element.tag, secret_redactor) != element.tag:
                raise ValueError("XML element names cannot be safely redacted.")
            element.text = _redact_xml_text(element.text, secret_redactor)
            element.tail = _redact_xml_text(element.tail, secret_redactor)
            for name, value in list(element.attrib.items()):
                counter[0] += 1
                if counter[0] > MAX_XML_NODES:
                    raise ValueError("XML artifact exceeds structural complexity limits.")
                if _redact_xml_text(name, secret_redactor) != name:
                    raise ValueError("XML attribute names cannot be safely redacted.")
                element.set(name, _redact_xml_text(value, secret_redactor))
            for child in element:
                visit(child, depth + 1)

        visit(root, 1)
        return ET.tostring(root, encoding="utf-8", xml_declaration=True, short_empty_elements=True)
    except DefusedXmlException:
        raise ValueError("XML DTDs and entities are forbidden.") from None
    except (UnicodeDecodeError, UnicodeEncodeError, ET.ParseError, RecursionError):
        raise ValueError("XML artifact is not valid supported UTF-8 XML.") from None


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
        # Media type tokens are case-insensitive under the MIME/RFC contract.
        media_type = artifact.media_type.lower()
        # Only explicitly supported text formats are parsed and scrubbed.
        # JSON is transformed structurally; no byte-level replacement is used.
        if media_type == "text/plain":
            try:
                text_content = content.decode("utf-8", errors="strict")
                content = secret_redactor.redact_text(text_content).encode("utf-8")
            except (UnicodeDecodeError, UnicodeEncodeError):
                raise ValueError(
                    "Credentialed plain-text artifact is not valid UTF-8."
                ) from None
        elif media_type == "application/json" or media_type.endswith("+json"):
            content = _redact_json_artifact(content, secret_redactor)
        elif media_type in {"application/xml", "text/xml"} or media_type.endswith("+xml"):
            content = _redact_xml_artifact(content, secret_redactor)
        else:
            raise ValueError(
                "Credentialed artifact is not a supported text format."
            )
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
