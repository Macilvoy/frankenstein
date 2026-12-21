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
