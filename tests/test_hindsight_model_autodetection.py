from __future__ import annotations

from types import SimpleNamespace

from core.context.hindsight import HindsightMemoryConfig, HindsightMemoryProvider
from core.credentials.references import CredentialReference


class _CredentialValue:
    def reveal(self):
        return "local-test-secret"


class _CredentialProvider:
    def resolve(self, reference):
        assert reference.id == "local-model-api-key"
        return _CredentialValue()


class _ModelDiscovery:
    def __init__(self):
        self.models = ["model/first", "model/second"]
        self.calls = 0

    def discover(self, api_key, *, preferred_model_id=None):
        assert api_key == "local-test-secret"
        model_id = self.models[self.calls]
        self.calls += 1
        return SimpleNamespace(
            descriptor=SimpleNamespace(identifier=model_id),
        )


class _Process:
    def __init__(self, command, env):
        self.command = command
        self.environment = dict(env)
        self.returncode = None

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 0

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.returncode = -9


def test_hindsight_redetects_model_and_restarts_only_its_managed_child(monkeypatch):
    discovery = _ModelDiscovery()
    launched = []

    def fake_popen(command, **kwargs):
        process = _Process(command, kwargs["env"])
        launched.append(process)
        return process

    monkeypatch.setattr("core.context.hindsight.subprocess.Popen", fake_popen)
    monkeypatch.setattr("core.context.hindsight.time.sleep", lambda _seconds: None)

    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(),
        executable="hindsight-api",
        credential_provider=_CredentialProvider(),
        credential_reference=CredentialReference(
            id="local-model-api-key",
            scope="user-global",
            provider="os_credential_store",
            key="local-model-api-key",
            type="api_key",
        ),
        local_model_discovery=discovery,
    )
    monkeypatch.setattr(provider, "_ready", lambda timeout_seconds=2.0: True)

    assert provider.start() == "Frankenstein-managed Hindsight API is healthy."
    assert launched[0].environment["HINDSIGHT_API_LLM_MODEL"] == "model/first"
    assert launched[0].environment["HINDSIGHT_API_LLM_API_KEY"] == "local-test-secret"

    assert provider.start() == "Frankenstein-managed Hindsight API is healthy."
    assert launched[0].returncode == 0
    assert launched[1].environment["HINDSIGHT_API_LLM_MODEL"] == "model/second"
    assert discovery.calls == 2
    assert "HINDSIGHT_API_LLM_API_KEY" not in __import__("os").environ
    provider.close()

def test_hindsight_reports_safe_local_model_discovery_reason():
    from integrations.local_model_endpoint import LocalModelDiscoveryError
    from core.context.hindsight import HindsightProviderError

    class FailingDiscovery:
        def discover(self, api_key, *, preferred_model_id=None):
            raise LocalModelDiscoveryError(
                "Local model endpoint reports multiple models but does not identify the active model."
            )

    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(),
        executable="hindsight-api",
        credential_provider=_CredentialProvider(),
        credential_reference=CredentialReference(
            id="local-model-api-key",
            scope="user-global",
            provider="os_credential_store",
            key="local-model-api-key",
            type="api_key",
        ),
        local_model_discovery=FailingDiscovery(),
    )

    try:
        try:
            provider.start()
        except HindsightProviderError as exc:
            assert "multiple models" in str(exc)
            assert "Hindsight was not started" in str(exc)
        else:
            raise AssertionError("Expected model discovery failure.")
    finally:
        provider.close()

