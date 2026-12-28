from __future__ import annotations

from unittest.mock import patch
from types import SimpleNamespace

from core.context.hindsight import HindsightMemoryConfig, HindsightMemoryProvider
from core.credentials.providers import CredentialValue
from core.credentials.references import CredentialReference


class _CredentialProvider:
    def resolve(self, reference):
        assert reference.id == "local-model-api-key"
        return CredentialValue("stored-local-key")


class _ModelDiscovery:
    def discover(self, api_key, *, preferred_model_id=None):
        assert api_key == "stored-local-key"
        return SimpleNamespace(
            descriptor=SimpleNamespace(identifier=preferred_model_id or "local/model-from-endpoint"),
        )


class _Process:
    returncode = None

    def poll(self):
        return None

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        return 0

    def kill(self):
        self.returncode = -9


def test_hindsight_receives_stored_key_only_in_child_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("HINDSIGHT_API_LLM_API_KEY", "inherited-untrusted-key")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    captured = {}
    child_environment = []
    process = _Process()

    def fake_popen(*args, **kwargs):
        child_environment.append(kwargs["env"])
        captured.update(kwargs["env"])
        return process

    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(base_url="http://127.0.0.1:8890"),
        executable="hindsight-api",
        credential_provider=_CredentialProvider(),
        credential_reference=CredentialReference(
            id="local-model-api-key",
            scope="user-global",
            provider="os_credential_store",
            key="local-model-api-key",
            type="api_key",
        ),
        local_model_discovery=_ModelDiscovery(),
    )
    monkeypatch.setattr(provider, "_ready", lambda timeout_seconds=2.0: True)
    with patch("core.context.hindsight.subprocess.Popen", side_effect=fake_popen):
        with patch("core.context.hindsight.time.sleep"):
            provider.start()

    assert captured["HINDSIGHT_API_LLM_API_KEY"] == "stored-local-key"
    assert captured["HINDSIGHT_API_LLM_PROVIDER"] == "openai"
    assert captured["HINDSIGHT_API_LLM_BASE_URL"] == "http://127.0.0.1:49994/v1"
    assert captured["HINDSIGHT_API_LLM_MODEL"] == "local/model-from-endpoint"
    assert __import__("os").environ["HINDSIGHT_API_LLM_API_KEY"] == "inherited-untrusted-key"
    assert "HINDSIGHT_API_LLM_API_KEY" not in child_environment[0]
    provider.close()


def test_hindsight_does_not_start_without_configured_stored_key(monkeypatch):
    class _MissingCredentialProvider:
        def resolve(self, reference):
            from core.credentials.providers import CredentialProviderError
            raise CredentialProviderError("missing")

    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(base_url="http://127.0.0.1:8890"),
        executable="hindsight-api",
        credential_provider=_MissingCredentialProvider(),
        credential_reference=CredentialReference(
            id="local-model-api-key",
            scope="user-global",
            provider="os_credential_store",
            key="local-model-api-key",
            type="api_key",
        ),
    )
    with patch("core.context.hindsight.subprocess.Popen") as popen:
        from core.context.hindsight import HindsightProviderError
        try:
            provider.start()
        except HindsightProviderError as exc:
            assert "credential is unavailable" in str(exc)
        else:
            raise AssertionError("Hindsight unexpectedly started without a credential")
        popen.assert_not_called()



def test_frank_credentials_alias_delegates_without_application_startup(monkeypatch):
    import core.credentials.cli as credentials_cli
    from core.cli import main

    observed = {}
    def fake_credentials_main(argv):
        observed["argv"] = list(argv)
        return 7

    monkeypatch.setattr(credentials_cli, "main", fake_credentials_main)
    assert main(["credentials", "local-model", "status"]) == 7
    assert observed["argv"] == ["local-model", "status"]
