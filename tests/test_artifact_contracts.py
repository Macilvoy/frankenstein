from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from integrations import codex as codex_module
from integrations.artifacts import HarnessArtifact, validate_artifact_content
from integrations.codex import CodexAdapter
from integrations.contracts import HarnessExecutionError


def _execution(root: Path, execution_id: str = "execution-test") -> Path:
    directory = root / execution_id
    directory.mkdir()
    (directory / "manifest.json").write_text(
        json.dumps({
            "schema_version": 1,
            "execution_id": execution_id,
            "harness_id": "codex",
            "state": "succeeded",
        }),
        encoding="utf-8",
    )
    (directory / "artifacts").mkdir()
    return directory


def test_artifact_contract_rejects_unsafe_names_and_invalid_sizes():
    digest = hashlib.sha256(b"x").hexdigest()
    artifact_id = hashlib.sha256(b"result.txt").hexdigest()
    with pytest.raises(ValueError):
        HarnessArtifact(artifact_id, "../result.txt", "text/plain", 1, digest)
    with pytest.raises(ValueError):
        HarnessArtifact(artifact_id, "result.txt", "text/plain", -1, digest)


def test_artifact_contract_rejects_reserved_names_and_mismatched_ids():
    digest = hashlib.sha256(b"x").hexdigest()
    with pytest.raises(ValueError):
        HarnessArtifact.identify("CON.txt", "text/plain", 1, digest)
    with pytest.raises(ValueError):
        HarnessArtifact("0" * 64, "result.txt", "text/plain", 1, digest)


def test_artifact_content_must_match_declared_size_and_hash():
    content = b"verified artifact"
    artifact = HarnessArtifact.identify(
        "result.txt", "text/plain", len(content), hashlib.sha256(content).hexdigest()
    )
    assert validate_artifact_content(artifact, content) == content
    changed = HarnessArtifact.identify(
        "result.txt", "text/plain", len(content), hashlib.sha256(b"tampered").hexdigest()
    )
    assert changed.artifact_id != artifact.artifact_id
    with pytest.raises(ValueError):
        validate_artifact_content(artifact, b"tampered")


def test_codex_artifacts_are_discovered_and_read_without_exposing_paths(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(codex_module, "_execution_data_root", lambda: tmp_path)
    directory = _execution(tmp_path)
    content = b"deliverable"
    (directory / "artifacts" / "result.txt").write_bytes(content)

    adapter = CodexAdapter(executable="codex")
    artifacts = adapter.list_artifacts("execution-test")

    assert len(artifacts) == 1
    artifact = artifacts[0]
    assert artifact.name == "result.txt"
    assert artifact.size_bytes == len(content)
    assert artifact.sha256 == hashlib.sha256(content).hexdigest()
    assert str(directory) not in repr(artifact)
    assert adapter.read_artifact("execution-test", artifact.artifact_id) == content


def test_codex_artifact_discovery_rejects_nonterminal_execution(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(codex_module, "_execution_data_root", lambda: tmp_path)
    directory = _execution(tmp_path)
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["state"] = "running"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    adapter = CodexAdapter(executable="codex")
    with pytest.raises(HarnessExecutionError):
        adapter.list_artifacts("execution-test")


def test_codex_artifact_discovery_rejects_execution_symlink(tmp_path, monkeypatch):
    monkeypatch.setattr(codex_module, "_execution_data_root", lambda: tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "artifacts").mkdir()
    (outside / "manifest.json").write_text("{}", encoding="utf-8")
    link = tmp_path / "execution-link"
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlink creation is unavailable.")

    adapter = CodexAdapter(executable="codex")
    with pytest.raises(HarnessExecutionError):
        adapter.list_artifacts("execution-link")


def test_codex_artifact_discovery_rejects_tampered_content(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(codex_module, "_execution_data_root", lambda: tmp_path)
    directory = _execution(tmp_path)
    path = directory / "artifacts" / "result.txt"
    path.write_bytes(b"original")
    adapter = CodexAdapter(executable="codex")
    artifact = adapter.list_artifacts("execution-test")[0]
    path.write_bytes(b"modified")

    with pytest.raises(HarnessExecutionError):
        adapter.read_artifact("execution-test", artifact.artifact_id)



def test_codex_artifact_discovery_rejects_symbolic_link_files(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(codex_module, "_execution_data_root", lambda: tmp_path)
    directory = _execution(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    link = directory / "artifacts" / "linked.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("File symlink creation is unavailable.")

    adapter = CodexAdapter(executable="codex")
    with pytest.raises(HarnessExecutionError):
        adapter.list_artifacts("execution-test")


def test_codex_artifact_discovery_rejects_hard_link_files(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(codex_module, "_execution_data_root", lambda: tmp_path)
    directory = _execution(tmp_path)
    original = tmp_path / "outside.txt"
    original.write_text("outside", encoding="utf-8")
    linked = directory / "artifacts" / "linked.txt"
    try:
        linked.hardlink_to(original)
    except OSError:
        pytest.skip("Hard-link creation is unavailable.")

    adapter = CodexAdapter(executable="codex")
    with pytest.raises(HarnessExecutionError):
        adapter.list_artifacts("execution-test")


def test_artifact_redaction_requires_explicit_verification_and_reidentifies_bytes():
    from integrations.artifacts import (
        ArtifactRedactionResult,
        redact_and_validate_artifact,
    )

    original = b"report contains secret-value"
    artifact = HarnessArtifact.identify(
        "report.bin", "application/octet-stream", len(original),
        hashlib.sha256(original).hexdigest(),
    )

    class Redactor:
        def redact_artifact(self, artifact, content):
            assert content == original
            return ArtifactRedactionResult(
                content.replace(b"secret-value", b"[REDACTED]"),
                verified=True,
            )

    safe_artifact, safe_content = redact_and_validate_artifact(
        artifact, original, Redactor()
    )
    assert b"secret-value" not in safe_content
    assert safe_artifact.sha256 == hashlib.sha256(safe_content).hexdigest()
    assert safe_artifact.artifact_id != artifact.artifact_id
    assert validate_artifact_content(safe_artifact, safe_content) == safe_content


def test_artifact_redaction_fails_closed_without_verified_result():
    from integrations.artifacts import (
        ArtifactRedactionResult,
        redact_and_validate_artifact,
    )

    original = b"opaque binary"
    artifact = HarnessArtifact.identify(
        "payload.bin", "application/octet-stream", len(original),
        hashlib.sha256(original).hexdigest(),
    )

    class UnverifiedRedactor:
        def redact_artifact(self, artifact, content):
            return ArtifactRedactionResult(content, verified=False)

    with pytest.raises(ValueError, match="not explicitly verified"):
        redact_and_validate_artifact(artifact, original, UnverifiedRedactor())


def test_artifact_redaction_rejects_invalid_redactor_and_oversize_output():
    from integrations.artifacts import (
        ArtifactRedactionResult,
        MAX_ARTIFACT_BYTES,
        redact_and_validate_artifact,
    )

    original = b"x"
    artifact = HarnessArtifact.identify(
        "payload.bin", "application/octet-stream", 1,
        hashlib.sha256(original).hexdigest(),
    )
    with pytest.raises(TypeError, match="redact_artifact"):
        redact_and_validate_artifact(artifact, original, object())

    class OversizeRedactor:
        def redact_artifact(self, artifact, content):
            return ArtifactRedactionResult(
                b"x" * (MAX_ARTIFACT_BYTES + 1), verified=True
            )

    with pytest.raises(ValueError, match="exceeds the allowed size"):
        redact_and_validate_artifact(artifact, original, OversizeRedactor())


class _LiteralSecretRedactor:
    def __init__(self, secrets=("secret-value",)):
        self.secrets = secrets

    def redact_text(self, value):
        for secret in self.secrets:
            value = value.replace(secret, "[REDACTED]")
        return value


def test_credentialed_json_artifact_is_structurally_redacted_and_reidentified():
    from integrations.artifacts import (
        ArtifactRedactionResult,
        redact_and_validate_artifact,
    )

    original = (
        b'{"secret-value":"secret-value","nested":[{"message":"prefix secret-value"}],'
        b'"count":3,"enabled":true,"nothing":null}'
    )
    artifact = HarnessArtifact.identify(
        "report.json", "application/json", len(original),
        hashlib.sha256(original).hexdigest(),
    )

    class VerifyingRedactor:
        def redact_artifact(self, artifact, content):
            parsed = json.loads(content)
            assert "secret-value" not in content.decode("utf-8")
            assert parsed["[REDACTED]"] == "[REDACTED]"
            return ArtifactRedactionResult(content, verified=True)

    safe_artifact, safe_content = redact_and_validate_artifact(
        artifact, original, VerifyingRedactor(),
        secret_redactor=_LiteralSecretRedactor(),
    )

    assert json.loads(safe_content) == {
        "[REDACTED]": "[REDACTED]",
        "nested": [{"message": "prefix [REDACTED]"}],
        "count": 3,
        "enabled": True,
        "nothing": None,
    }
    assert safe_artifact.sha256 == hashlib.sha256(safe_content).hexdigest()
    assert safe_artifact.artifact_id != artifact.artifact_id


@pytest.mark.parametrize(
    "payload",
    [
        b'{"duplicate":1,"duplicate":2}',
        b'{"secret-value":1,"[REDACTED]":2}',
        b'{"number":NaN}',
        b'{"number":Infinity}',
        b'{"unterminated":',
    ],
)
def test_credentialed_json_artifact_rejects_ambiguous_or_invalid_json(payload):
    from integrations.artifacts import (
        ArtifactRedactionResult,
        redact_and_validate_artifact,
    )

    artifact = HarnessArtifact.identify(
        "report.json", "application/json", len(payload),
        hashlib.sha256(payload).hexdigest(),
    )

    class Redactor:
        def redact_artifact(self, artifact, content):
            return ArtifactRedactionResult(content, verified=True)

    with pytest.raises(ValueError):
        redact_and_validate_artifact(
            artifact, payload, Redactor(),
            secret_redactor=_LiteralSecretRedactor(),
        )


def test_credentialed_json_artifact_enforces_size_and_structural_limits():
    from integrations.artifacts import (
        ArtifactRedactionResult,
        MAX_JSON_ARTIFACT_BYTES,
        redact_and_validate_artifact,
    )

    class Redactor:
        def redact_artifact(self, artifact, content):
            return ArtifactRedactionResult(content, verified=True)

    oversized = b'{"data":"' + b"x" * MAX_JSON_ARTIFACT_BYTES + b'"}'
    artifact = HarnessArtifact.identify(
        "large.json", "application/json", len(oversized),
        hashlib.sha256(oversized).hexdigest(),
    )
    with pytest.raises(ValueError, match="size limit"):
        redact_and_validate_artifact(
            artifact, oversized, Redactor(),
            secret_redactor=_LiteralSecretRedactor(),
        )

    nested = b'[' * 66 + b'0' + b']' * 66
    artifact = HarnessArtifact.identify(
        "deep.json", "application/json", len(nested),
        hashlib.sha256(nested).hexdigest(),
    )
    with pytest.raises(ValueError, match="complexity"):
        redact_and_validate_artifact(
            artifact, nested, Redactor(),
            secret_redactor=_LiteralSecretRedactor(),
        )


def test_credentialed_json_suffix_media_type_is_supported():
    from integrations.artifacts import (
        ArtifactRedactionResult,
        redact_and_validate_artifact,
    )

    content = b'{"value":"secret-value"}'
    artifact = HarnessArtifact.identify(
        "report.json", "application/vnd.example+json", len(content),
        hashlib.sha256(content).hexdigest(),
    )

    class Redactor:
        def redact_artifact(self, artifact, content):
            assert b"secret-value" not in content
            return ArtifactRedactionResult(content, verified=True)

    _, safe = redact_and_validate_artifact(
        artifact, content, Redactor(),
        secret_redactor=_LiteralSecretRedactor(),
    )
    assert json.loads(safe)["value"] == "[REDACTED]"


def test_credentialed_xml_artifact_redacts_text_and_attribute_values():
    from integrations.artifacts import ArtifactRedactionResult, redact_and_validate_artifact
    import xml.etree.ElementTree as ET
    original = b'<?xml version="1.0"?><report token="secret-value"><message>prefix secret-value</message><empty /></report>'
    artifact = HarnessArtifact.identify("report.xml", "application/xml", len(original), hashlib.sha256(original).hexdigest())
    class Redactor:
        def redact_artifact(self, artifact, content):
            assert b"secret-value" not in content
            return ArtifactRedactionResult(content, verified=True)
    safe_artifact, safe = redact_and_validate_artifact(artifact, original, Redactor(), secret_redactor=_LiteralSecretRedactor())
    root = ET.fromstring(safe)
    assert root.attrib["token"] == "[REDACTED]"
    assert root.findtext("message") == "prefix [REDACTED]"
    assert root.find("empty") is not None
    assert safe_artifact.sha256 == hashlib.sha256(safe).hexdigest()
    assert safe_artifact.artifact_id != artifact.artifact_id


@pytest.mark.parametrize("payload", [
    b'<!DOCTYPE report [<!ENTITY secret "secret-value">]><report>&secret;</report>',
    b'<!DOCTYPE report SYSTEM "file:///private/secret"><report />',
    b'<report><message>unterminated</report>',
    bytes([0xff]) + b'<report />',
    b'<!-- secret-value --><report />',
    b'<?target secret-value?><report />',
    b'<report><!-- secret-value --></report>',
    b'<report><?target secret-value?></report>',
])
def test_credentialed_xml_artifact_rejects_unsafe_or_unsupported_constructs(payload):
    from integrations.artifacts import ArtifactRedactionResult, redact_and_validate_artifact
    artifact = HarnessArtifact.identify("report.xml", "application/xml", len(payload), hashlib.sha256(payload).hexdigest())
    class Redactor:
        def redact_artifact(self, artifact, content):
            return ArtifactRedactionResult(content, verified=True)
    with pytest.raises(ValueError):
        redact_and_validate_artifact(artifact, payload, Redactor(), secret_redactor=_LiteralSecretRedactor())


def test_credentialed_xml_artifact_rejects_secret_in_element_or_attribute_names():
    from integrations.artifacts import ArtifactRedactionResult, redact_and_validate_artifact
    class Redactor:
        def redact_artifact(self, artifact, content):
            return ArtifactRedactionResult(content, verified=True)
    for payload in (b'<secret-value />', b'<report secret-value="x" />'):
        artifact = HarnessArtifact.identify("report.xml", "application/xml", len(payload), hashlib.sha256(payload).hexdigest())
        with pytest.raises(ValueError, match="names cannot be safely redacted"):
            redact_and_validate_artifact(artifact, payload, Redactor(), secret_redactor=_LiteralSecretRedactor())


def test_credentialed_xml_artifact_enforces_size_and_structural_limits():
    from integrations.artifacts import ArtifactRedactionResult, MAX_XML_ARTIFACT_BYTES, redact_and_validate_artifact
    class Redactor:
        def redact_artifact(self, artifact, content):
            return ArtifactRedactionResult(content, verified=True)
    oversized = b"<r>" + b"x" * MAX_XML_ARTIFACT_BYTES + b"</r>"
    artifact = HarnessArtifact.identify("large.xml", "application/xml", len(oversized), hashlib.sha256(oversized).hexdigest())
    with pytest.raises(ValueError, match="size limit"):
        redact_and_validate_artifact(artifact, oversized, Redactor(), secret_redactor=_LiteralSecretRedactor())
    deep = b"<a>" * 66 + b"x" + b"</a>" * 66
    artifact = HarnessArtifact.identify("deep.xml", "application/xml", len(deep), hashlib.sha256(deep).hexdigest())
    with pytest.raises(ValueError, match="complexity"):
        redact_and_validate_artifact(artifact, deep, Redactor(), secret_redactor=_LiteralSecretRedactor())


def test_credentialed_xml_suffix_media_type_is_supported():
    from integrations.artifacts import ArtifactRedactionResult, redact_and_validate_artifact
    import xml.etree.ElementTree as ET
    content = b'<report value="secret-value" />'
    artifact = HarnessArtifact.identify("report.xml", "application/vnd.example+xml", len(content), hashlib.sha256(content).hexdigest())
    class Redactor:
        def redact_artifact(self, artifact, content):
            assert b"secret-value" not in content
            return ArtifactRedactionResult(content, verified=True)
    _, safe = redact_and_validate_artifact(artifact, content, Redactor(), secret_redactor=_LiteralSecretRedactor())
    assert ET.fromstring(safe).attrib["value"] == "[REDACTED]"



@pytest.mark.parametrize(
    ("media_type", "payload", "expected"),
    [
        ("TEXT/PLAIN", b"secret-value", b"[REDACTED]"),
        ("APPLICATION/JSON", b'{"value":"secret-value"}', b'{"value":"[REDACTED]"}'),
        ("Application/Vnd.Example+Json", b'{"value":"secret-value"}', b'{"value":"[REDACTED]"}'),
        ("APPLICATION/XML", b'<report>secret-value</report>', None),
        ("Application/Vnd.Example+Xml", b'<report>secret-value</report>', None),
    ],
)
def test_credentialed_artifact_redaction_matches_media_types_case_insensitively(
    media_type, payload, expected
):
    from integrations.artifacts import ArtifactRedactionResult, redact_and_validate_artifact
    artifact = HarnessArtifact.identify(
        "result.txt", media_type, len(payload), hashlib.sha256(payload).hexdigest()
    )

    class Redactor:
        def redact_artifact(self, artifact, content):
            assert b"secret-value" not in content
            return ArtifactRedactionResult(content, verified=True)

    _, safe = redact_and_validate_artifact(
        artifact, payload, Redactor(), secret_redactor=_LiteralSecretRedactor()
    )
    if expected is not None:
        assert safe == expected
    else:
        assert b"[REDACTED]" in safe
