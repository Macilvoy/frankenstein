from __future__ import annotations

import json
import subprocess

import pytest

from integrations.contracts import (
    AvailabilityStatus,
    HarnessDescriptor,
    HarnessInspection,
    ModelDescriptor,
)
from integrations.model_discovery import HermesModelDiscoveryProvider, OmpModelDiscoveryProvider


def _inspection(identifier: str = "omp") -> HarnessInspection:
    return HarnessInspection(
        descriptor=HarnessDescriptor(
            identifier=identifier,
            display_name=identifier,
            availability=AvailabilityStatus.AVAILABLE,
        ),
        availability=AvailabilityStatus.AVAILABLE,
    )


def _row(**overrides):
    row = {
        "provider": "openai-codex",
        "kind": "chat",
        "id": "gpt-example",
        "selector": "openai-codex/gpt-example",
        "name": "Example Model",
        "contextWindow": 128000,
        "maxTokens": 8192,
    }
    row.update(overrides)
    return row


def _install_catalog(monkeypatch, payload, *, returncode=0):
    calls = []
    environment = {"PATH": "safe-path"}

    def build_environment(delivery, *, harness_id):
        assert delivery is None
        assert harness_id == "omp"
        return environment, None

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command,
            returncode,
            stdout=json.dumps(payload),
            stderr="private provider diagnostic",
        )

    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        build_environment,
    )
    monkeypatch.setattr("integrations.model_discovery.subprocess.run", run)
    return calls, environment


def test_omp_catalog_parses_chat_models_and_records_verified_catalog_membership(monkeypatch):
    calls, environment = _install_catalog(
        monkeypatch,
        {
            "models": [
                _row(),
                _row(provider="local", id="qwen", selector="local/qwen"),
                _row(kind="embedding", id="embed", selector="openai-codex/embed"),
                _row(selector="incorrect-selector"),
            ]
        },
    )
    provider = OmpModelDiscoveryProvider(
        executable="omp-test", timeout_seconds=7, max_output_chars=8192
    )

    models = provider.list_models("omp")

    assert len(models) == 2
    first, second = models
    assert first.identifier == "openai-codex/gpt-example"
    assert first.provider == "openai-codex"
    assert first.display_name == "Example Model"
    assert first.context_window == 128000
    assert first.max_output_tokens == 8192
    assert first.local is None
    assert second.identifier == "local/qwen"

    command, kwargs = calls[0]
    assert command == [
        "omp-test", "models", "--json", "--no-extensions"
    ]
    assert kwargs["timeout"] == 7
    assert kwargs["shell"] is False
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert environment == {}

    compatibility = provider.resolve(_inspection(), first)
    assert compatibility.compatible is True
    assert compatibility.harness_id == "omp"
    assert compatibility.model_id == first.identifier
    assert compatibility.provider_id == first.provider
    assert "not been tested" in compatibility.diagnostic


def test_omp_compatibility_requires_membership_in_latest_catalog(monkeypatch):
    _install_catalog(monkeypatch, {"models": [_row()]})
    provider = OmpModelDiscoveryProvider(executable="omp-test")
    discovered, = provider.list_models("omp")

    forged = ModelDescriptor(
        identifier=discovered.identifier,
        provider="different-provider",
    )
    assert provider.resolve(_inspection(), forged).compatible is False
    assert provider.resolve(_inspection("codex"), discovered).compatible is False
    assert provider.resolve(
        _inspection(),
        ModelDescriptor(identifier="openai-codex/not-listed", provider="openai-codex"),
    ).compatible is False


def test_new_catalog_snapshot_invalidates_models_removed_from_catalog(monkeypatch):
    payloads = [
        {"models": [_row()]},
        {"models": []},
    ]
    calls = []

    def run(command, **kwargs):
        payload = payloads.pop(0)
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        lambda delivery, *, harness_id: ({"PATH": "safe"}, None),
    )
    monkeypatch.setattr("integrations.model_discovery.subprocess.run", run)
    provider = OmpModelDiscoveryProvider(executable="omp-test")
    model, = provider.list_models("omp")
    assert provider.resolve(_inspection(), model).compatible is True

    assert provider.list_models("omp") == ()
    assert provider.resolve(_inspection(), model).compatible is False
    assert len(calls) == 2


def test_omp_catalog_rejects_invalid_payload_and_nonzero_exit(monkeypatch):
    _install_catalog(monkeypatch, {"unexpected": []})
    provider = OmpModelDiscoveryProvider(executable="omp-test")
    with pytest.raises(ValueError, match="invalid structure"):
        provider.list_models("omp")

    _install_catalog(monkeypatch, {"models": []}, returncode=2)
    with pytest.raises(RuntimeError, match="command failed"):
        provider.list_models("omp")


def test_omp_catalog_rejects_oversized_and_invalid_json(monkeypatch):
    _install_catalog(monkeypatch, {"models": []})
    provider = OmpModelDiscoveryProvider(
        executable="omp-test", max_output_chars=1024
    )

    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, "x" * 1025, ""
        ),
    )
    with pytest.raises(ValueError, match="exceeded its limit"):
        provider.list_models("omp")

    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, "{", ""
        ),
    )
    with pytest.raises(ValueError, match="invalid JSON"):
        provider.list_models("omp")


def test_omp_catalog_requires_executable_and_supported_harness():
    missing = OmpModelDiscoveryProvider(executable=None)
    missing.executable = None
    with pytest.raises(RuntimeError, match="executable was not found"):
        missing.list_models("omp")

    provider = OmpModelDiscoveryProvider(executable="omp-test")
    with pytest.raises(NotImplementedError, match="No model catalog provider"):
        provider.list_models("codex")


@pytest.mark.parametrize("value", [True, False, 0, -1, 1.5, "128000", None])
def test_omp_catalog_ignores_invalid_numeric_metadata(value):
    model = OmpModelDiscoveryProvider._parse_model(
        _row(contextWindow=value, maxTokens=value)
    )
    assert model is not None
    assert model.context_window is None
    assert model.max_output_tokens is None


def test_omp_catalog_uses_identifier_when_display_name_is_missing():
    model = OmpModelDiscoveryProvider._parse_model(_row(name=" "))
    assert model is not None
    assert model.display_name == "gpt-example"



def test_hermes_discovers_only_active_model_and_discards_api_key(monkeypatch):
    calls = []
    environment = {"PATH": "safe-path"}

    def build_environment(delivery, *, harness_id):
        assert delivery is None
        assert harness_id == "hermes"
        return environment, None

    def run(command, **kwargs):
        calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command,
            0,
            stdout=json.dumps({
                "default": "unsloth/Qwen4-35B-A3B-GGUF",
                "provider": "custom",
                "base_url": "http://localhost:8888/v1",
                "api_key": "sk-sensitive-secret",
            }),
            stderr="must not be exposed",
        )

    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        build_environment,
    )
    monkeypatch.setattr("integrations.model_discovery.subprocess.run", run)
    provider = HermesModelDiscoveryProvider(
        executable="hermes-test", timeout_seconds=6, max_output_chars=4096
    )

    models = provider.list_models("hermes")

    assert len(models) == 1
    model, = models
    assert model.identifier == "unsloth/Qwen4-35B-A3B-GGUF"
    assert model.provider == "custom"
    assert model.display_name == model.identifier
    assert model.context_window is None
    assert model.max_output_tokens is None
    assert model.local is None
    command, kwargs = calls[0]
    assert command == [
        "hermes-test", "config", "get", "model", "--json"
    ]
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs["shell"] is False
    assert kwargs["timeout"] == 6
    assert environment == {}
    assert "sk-sensitive-secret" not in repr(model)
    compatibility = provider.resolve(_inspection("hermes"), model)
    assert compatibility.compatible is True
    assert "not a provider-wide catalog" in compatibility.diagnostic
    assert provider.resolve(_inspection("omp"), model).compatible is False


def test_hermes_latest_active_model_snapshot_invalidates_previous_model(monkeypatch):
    payloads = [
        {"default": "model-a", "provider": "custom", "api_key": "secret"},
        {"default": "model-b", "provider": "custom", "api_key": "secret"},
    ]

    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, json.dumps(payloads.pop(0)), "")

    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        lambda delivery, *, harness_id: ({"PATH": "safe"}, None),
    )
    monkeypatch.setattr("integrations.model_discovery.subprocess.run", run)
    provider = HermesModelDiscoveryProvider(executable="hermes-test")
    first, = provider.list_models("hermes")
    assert provider.resolve(_inspection("hermes"), first).compatible is True

    second, = provider.list_models("hermes")
    assert second.identifier == "model-b"
    assert provider.resolve(_inspection("hermes"), first).compatible is False
    assert provider.resolve(_inspection("hermes"), second).compatible is True


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {},
        {"default": "model"},
        {"default": "", "provider": "custom"},
        {"default": "model", "provider": ""},
    ],
)
def test_hermes_rejects_missing_or_invalid_model_identity(monkeypatch, payload):
    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        lambda delivery, *, harness_id: ({"PATH": "safe"}, None),
    )
    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(payload), ""
        ),
    )
    provider = HermesModelDiscoveryProvider(executable="hermes-test")
    with pytest.raises(ValueError):
        provider.list_models("hermes")


def test_hermes_rejects_invalid_json_nonzero_exit_and_oversized_output(monkeypatch):
    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        lambda delivery, *, harness_id: ({"PATH": "safe"}, None),
    )
    provider = HermesModelDiscoveryProvider(
        executable="hermes-test", max_output_chars=1024
    )
    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, "{", ""
        ),
    )
    with pytest.raises(ValueError, match="invalid JSON"):
        provider.list_models("hermes")

    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, "x" * 1025, ""
        ),
    )
    with pytest.raises(ValueError, match="exceeded its limit"):
        provider.list_models("hermes")

    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 3, "", "private failure"
        ),
    )
    with pytest.raises(RuntimeError, match="command failed"):
        provider.list_models("hermes")


def test_hermes_requires_executable_and_supported_harness():
    missing = HermesModelDiscoveryProvider(executable=None)
    missing.executable = None
    with pytest.raises(RuntimeError, match="executable was not found"):
        missing.list_models("hermes")
    provider = HermesModelDiscoveryProvider(executable="hermes-test")
    with pytest.raises(NotImplementedError, match="No model catalog provider"):
        provider.list_models("codex")
