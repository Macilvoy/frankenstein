from __future__ import annotations

from pathlib import Path

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.cli import main
from core.credentials.providers import CredentialProviderError, CredentialValue
from core.credentials.state import CredentialIdentity, CredentialLifecycleStorage


class FakeNativeCredentialProvider:
    provider_id = "os_credential_store"

    def __init__(self):
        self.values = {}

    def set(self, reference, value):
        self.values[reference.key] = value

    def delete(self, reference):
        self.values.pop(reference.key, None)

    def resolve(self, reference):
        value = self.values.get(reference.key)
        if value is None:
            raise CredentialProviderError("missing")
        return CredentialValue(value)


def _configure(monkeypatch, tmp_path, provider):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "localappdata"))
    monkeypatch.setenv("FRANKENSTEIN_CREDENTIAL_LIFECYCLE_DIR", str(tmp_path / "lifecycle"))
    monkeypatch.setenv("FRANKENSTEIN_CREDENTIAL_AUDIT_DIR", str(tmp_path / "audit"))
    monkeypatch.setenv(
        "FRANKENSTEIN_CREDENTIAL_POLICY_PATH",
        str(Path(__file__).resolve().parents[1] / "config" / "credential-authorization-policy.json"),
    )
    monkeypatch.setattr("core.credentials.cli.OSCredentialStoreProvider", lambda: provider)


def test_local_model_cli_set_initializes_and_rotates_lifecycle_record(monkeypatch, tmp_path):
    provider = FakeNativeCredentialProvider()
    _configure(monkeypatch, tmp_path, provider)
    entered = iter(["first-local-key", "first-local-key", "second-local-key", "second-local-key"])
    monkeypatch.setattr("core.credentials.cli.getpass", lambda _prompt: next(entered))

    assert main(["local-model", "set"]) == 0
    identity = CredentialIdentity("user-global", "local-model-api-key")
    storage = CredentialLifecycleStorage(tmp_path / "lifecycle", permitted_scope="user-global")
    first_record = storage.get(identity)
    assert first_record is not None
    assert first_record.status == "active"
    assert first_record.revision == 1
    assert provider.values["local-model-api-key"] == "first-local-key"

    assert main(["local-model", "set"]) == 0
    second_record = storage.get(identity)
    assert second_record.status == "active"
    assert second_record.revision == 3
    assert second_record.last_operation == "rotated"
    assert provider.values["local-model-api-key"] == "second-local-key"

    events = CredentialAuditStorage(tmp_path / "audit", scope="user-global").verify()
    assert any(event.event_type == "credential.initialized" for event in events)
    assert any(event.event_type == "credential.rotated" for event in events)
    assert "first-local-key" not in repr(events)
    assert "second-local-key" not in repr(events)


def test_local_model_cli_revoke_invalidates_lifecycle_and_restore_reenables(monkeypatch, tmp_path):
    provider = FakeNativeCredentialProvider()
    _configure(monkeypatch, tmp_path, provider)
    entered = iter(["first-local-key", "first-local-key", "restored-local-key", "restored-local-key"])
    monkeypatch.setattr("core.credentials.cli.getpass", lambda _prompt: next(entered))

    assert main(["local-model", "set"]) == 0
    assert main(["local-model", "revoke"]) == 0
    assert "local-model-api-key" not in provider.values

    identity = CredentialIdentity("user-global", "local-model-api-key")
    storage = CredentialLifecycleStorage(tmp_path / "lifecycle", permitted_scope="user-global")
    revoked = storage.get(identity)
    assert revoked.status == "revoked"
    assert revoked.last_operation == "revoked"

    assert main(["local-model", "set"]) == 0
    restored = storage.get(identity)
    assert restored.status == "active"
    assert restored.last_operation == "restored"
    assert provider.values["local-model-api-key"] == "restored-local-key"

    events = CredentialAuditStorage(tmp_path / "audit", scope="user-global").verify()
    assert any(event.event_type == "credential.provider_entry_deleted" for event in events)
    assert any(event.event_type == "credential.restored" for event in events)


def test_local_model_cli_status_never_displays_credential_value(monkeypatch, tmp_path, capsys):
    provider = FakeNativeCredentialProvider()
    provider.set(
        type("Reference", (), {"key": "local-model-api-key"})(),
        "private-local-key",
    )
    _configure(monkeypatch, tmp_path, provider)

    assert main(["local-model", "status"]) == 0
    output = capsys.readouterr().out
    assert "configured" in output
    assert "private-local-key" not in output


def test_local_model_status_reports_detected_model_without_exposing_key(monkeypatch, tmp_path, capsys):
    provider = FakeNativeCredentialProvider()
    _configure(monkeypatch, tmp_path, provider)
    entered = iter(["private-local-key", "private-local-key"])
    monkeypatch.setattr("core.credentials.cli.getpass", lambda _prompt: next(entered))

    class FakeDiscovery:
        def __init__(self, **_kwargs):
            pass

        def discover(self, api_key, *, preferred_model_id=None):
            assert api_key == "private-local-key"
            return type("Selection", (), {
                "descriptor": type("Model", (), {"identifier": "local/Qwen4-latest"})()
            })()

    monkeypatch.setattr("core.credentials.cli.LocalOpenAIModelDiscovery", FakeDiscovery)
    assert main(["local-model", "set"]) == 0
    assert main(["local-model", "status"]) == 0
    output = capsys.readouterr().out
    assert "Active local model: local/Qwen4-latest" in output
    assert "private-local-key" not in output
