from __future__ import annotations

import io
import json
import subprocess
import threading

import pytest

from integrations.contracts import (
    AvailabilityStatus,
    HarnessDescriptor,
    HarnessInspection,
    ModelDescriptor,
)
from integrations.model_discovery import (
    CodexModelDiscoveryProvider,
    CompositeModelDiscoveryProvider,
    OmpModelDiscoveryProvider,
)


def _inspection(identifier: str = "codex") -> HarnessInspection:
    return HarnessInspection(
        descriptor=HarnessDescriptor(
            identifier=identifier,
            display_name=identifier,
            availability=AvailabilityStatus.AVAILABLE,
        ),
        availability=AvailabilityStatus.AVAILABLE,
    )


def _model_row(**overrides):
    row = {
        "id": "catalog-id",
        "model": "gpt-example",
        "displayName": "Example GPT",
        "hidden": False,
        "inputModalities": ["text", "image"],
    }
    row.update(overrides)
    return row


def _rpc_output(
    *,
    provider="openai",
    models=None,
    next_cursor=None,
    include_initialize=True,
    include_provider=True,
    include_models=True,
):
    messages = []
    if include_initialize:
        messages.append({"id": 0, "result": {}})
    if include_provider:
        messages.append({
            "id": 1,
            "result": {
                "data": [{"id": provider, "name": "OpenAI"}],
                "defaultProviderId": provider,
                "canChangeDefault": True,
            },
        })
    if include_models:
        messages.append({
            "id": 2,
            "result": {
                "data": models if models is not None else [_model_row()],
                "nextCursor": next_cursor,
            },
        })
    return "".join(json.dumps(item) + "\n" for item in messages)


class _RecordingStdin(io.StringIO):
    def close(self):
        self.flush()


class _FakeProcess:
    def __init__(self, output, returncode=0):
        self.stdin = _RecordingStdin()
        self.stdout = io.StringIO(output)
        self.returncode = returncode
        self._terminated = False

    def wait(self, timeout=None):
        if not self._terminated:
            raise subprocess.TimeoutExpired("codex app-server", timeout)
        return self.returncode

    def poll(self):
        if self._terminated or self.returncode != 0:
            return self.returncode
        return None

    def terminate(self):
        self._terminated = True

    def kill(self):
        self._terminated = True


def _install_rpc(monkeypatch, output, *, returncode=0):
    calls = []
    environment = {"PATH": "safe-path", "HOME": "safe-home"}

    def build_environment(delivery, *, harness_id):
        assert delivery is None
        assert harness_id == "codex"
        return environment, None

    def popen(command, **kwargs):
        process = _FakeProcess(output, returncode)
        calls.append((command, kwargs, process))
        return process

    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        build_environment,
    )
    monkeypatch.setattr("integrations.model_discovery.subprocess.Popen", popen)
    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, '{"models":[]}', ""
        ),
    )
    return calls, environment

def test_codex_catalog_uses_app_server_provider_and_model_list(monkeypatch):
    calls, environment = _install_rpc(monkeypatch, _rpc_output())
    provider = CodexModelDiscoveryProvider(
        executable="codex-test", timeout_seconds=9, page_limit=200
    )

    models = provider.list_models("codex")

    assert len(models) == 1
    model, = models
    assert model.identifier == "gpt-example"
    assert model.provider == "openai"
    assert model.display_name == "Example GPT"
    assert model.context_window is None
    assert model.local is None
    assert {item.capability for item in model.capabilities} == {
        "text-input", "image-input"
    }
    assert all(item.status.value == "verified" for item in model.capabilities)

    command, kwargs, process = calls[0]
    assert command == [
        "codex-test", "app-server", "--listen", "stdio://"
    ]
    assert kwargs["bufsize"] == 1
    assert kwargs["shell"] is False
    requests = [json.loads(line) for line in process.stdin.getvalue().splitlines()]
    assert [item["method"] for item in requests] == [
        "initialize", "initialized", "model/list", "modelProvider/list"
    ]
    assert requests[2]["params"] == {"limit": 200, "includeHidden": False}
    assert environment == {}

    compatibility = provider.resolve(_inspection(), model)
    assert compatibility.compatible is True
    assert compatibility.provider_id == "openai"
    assert "not been tested" in compatibility.diagnostic


def test_codex_catalog_joins_stdout_reader_before_closing_pipe(monkeypatch):
    output = _rpc_output()
    release_reader = threading.Event()
    reader_finished = threading.Event()

    class BlockingStdout:
        def __init__(self):
            self._lines = iter(output.splitlines(keepends=True))
            self.closed = False

        def __iter__(self):
            try:
                yield from self._lines
                # Model a pipe reader that remains blocked until the child
                # process is terminated during app-server cleanup.
                release_reader.wait(timeout=2)
            finally:
                reader_finished.set()

        def close(self):
            assert reader_finished.is_set()
            self.closed = True

    class BlockingProcess(_FakeProcess):
        def __init__(self):
            super().__init__(output)
            self.stdout = BlockingStdout()

        def terminate(self):
            release_reader.set()
            super().terminate()

    process = BlockingProcess()
    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        lambda delivery, *, harness_id: ({"PATH": "safe"}, None),
    )
    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.Popen",
        lambda command, **kwargs: process,
    )
    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, '{"models":[]}', ""
        ),
    )

    provider = CodexModelDiscoveryProvider(executable="codex-test")
    models = provider.list_models("codex")

    assert len(models) == 1
    assert reader_finished.is_set()
    assert process.stdout.closed


def test_codex_catalog_enriches_context_window_from_debug_models(monkeypatch):
    calls, _ = _install_rpc(monkeypatch, _rpc_output())
    debug_payload = {
        "models": [
            {
                "slug": "gpt-example",
                "context_window": 272000,
                "max_context_window": 872000,
                "effective_context_window_percent": 95,
            },
            {"slug": "unrelated-model", "context_window": 999999},
            {"slug": "invalid-model", "context_window": True},
        ]
    }
    debug_calls = []

    def run(command, **kwargs):
        debug_calls.append((command, kwargs))
        return subprocess.CompletedProcess(
            command, 0, json.dumps(debug_payload), ""
        )

    monkeypatch.setattr("integrations.model_discovery.subprocess.run", run)
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    model, = provider.list_models("codex")

    assert model.context_window == 272000
    assert debug_calls[0][0] == ["codex-test", "debug", "models"]
    assert debug_calls[0][1]["stdin"] is subprocess.DEVNULL
    assert debug_calls[0][1]["stderr"] is subprocess.DEVNULL
    assert debug_calls[0][1]["shell"] is False


@pytest.mark.parametrize(
    "returncode, stdout",
    [
        (1, "{}"),
        (0, "not-json"),
        (0, json.dumps({"models": [{"slug": "gpt-example", "context_window": True}]})),
        (0, json.dumps({"models": [{"slug": "different-model", "context_window": 128000}]})),
    ],
)
def test_codex_debug_catalog_failure_or_unmatched_metadata_is_nonfatal(
    monkeypatch, returncode, stdout
):
    _install_rpc(monkeypatch, _rpc_output())

    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, returncode, stdout, "")

    monkeypatch.setattr("integrations.model_discovery.subprocess.run", run)
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    model, = provider.list_models("codex")
    assert model.context_window is None


def test_codex_catalog_uses_active_custom_provider_identity(monkeypatch):
    _install_rpc(monkeypatch, _rpc_output(provider="local-gateway"))
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    model, = provider.list_models("codex")

    assert model.provider == "local-gateway"
    assert provider.resolve(_inspection(), model).compatible is True
    assert provider.resolve(
        _inspection(),
        ModelDescriptor(identifier=model.identifier, provider="openai"),
    ).compatible is False


def test_codex_catalog_snapshot_invalidates_removed_models(monkeypatch):
    outputs = [
        _rpc_output(models=[_model_row()]),
        _rpc_output(models=[]),
    ]

    def popen(command, **kwargs):
        return _FakeProcess(outputs.pop(0))

    monkeypatch.setattr(
        "integrations.model_discovery.build_subprocess_environment",
        lambda delivery, *, harness_id: ({"PATH": "safe"}, None),
    )
    monkeypatch.setattr("integrations.model_discovery.subprocess.Popen", popen)
    monkeypatch.setattr(
        "integrations.model_discovery.subprocess.run",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 0, '{"models":[]}', ""
        ),
    )
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    model, = provider.list_models("codex")
    assert provider.resolve(_inspection(), model).compatible is True

    assert provider.list_models("codex") == ()
    assert provider.resolve(_inspection(), model).compatible is False


def test_codex_catalog_rejects_incomplete_rpc_responses(monkeypatch):
    _install_rpc(monkeypatch, _rpc_output(include_models=False))
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    with pytest.raises(ValueError, match="incomplete"):
        provider.list_models("codex")


def test_codex_catalog_rejects_rpc_errors_without_leaking_server_details(monkeypatch):
    output = (
        json.dumps({"id": 0, "result": {}}) + "\n"
        + json.dumps({"id": 1, "error": {"code": -1, "message": "secret detail"}}) + "\n"
        + json.dumps({"id": 2, "result": {"data": [], "nextCursor": None}}) + "\n"
    )
    _install_rpc(monkeypatch, output)
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    with pytest.raises(ValueError, match="provider list request failed") as exc:
        provider.list_models("codex")
    assert "secret detail" not in str(exc.value)


def test_codex_catalog_rejects_pagination_instead_of_silently_truncating(monkeypatch):
    _install_rpc(monkeypatch, _rpc_output(next_cursor="next-page"))
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    with pytest.raises(ValueError, match="single-page discovery limit"):
        provider.list_models("codex")


def test_codex_catalog_rejects_nonzero_exit_and_oversized_output(monkeypatch):
    _install_rpc(monkeypatch, _rpc_output(), returncode=1)
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    with pytest.raises(RuntimeError, match="app-server model discovery failed"):
        provider.list_models("codex")

    _install_rpc(monkeypatch, "x" * 1025)
    provider = CodexModelDiscoveryProvider(
        executable="codex-test", max_output_chars=1024
    )
    with pytest.raises(ValueError, match="exceeded its limit"):
        provider.list_models("codex")


def test_codex_catalog_requires_executable_and_supported_harness():
    provider = CodexModelDiscoveryProvider(executable=None)
    provider.executable = None
    with pytest.raises(RuntimeError, match="executable was not found"):
        provider.list_models("codex")
    with pytest.raises(NotImplementedError, match="No model catalog provider"):
        CodexModelDiscoveryProvider(executable="codex-test").list_models("omp")


def test_codex_catalog_ignores_invalid_model_rows_and_uses_model_selector():
    provider = CodexModelDiscoveryProvider(executable="codex-test")
    assert provider._parse_model({"id": "only-id"}, "openai") is None
    model = provider._parse_model(
        _model_row(model="gpt-example-custom", displayName=" "),
        "custom",
    )
    assert model is not None
    assert model.identifier == "gpt-example-custom"
    assert model.display_name == "gpt-example-custom"


def test_composite_model_provider_dispatches_by_harness_identity(monkeypatch):
    omp = OmpModelDiscoveryProvider(executable="omp-test")
    codex = CodexModelDiscoveryProvider(executable="codex-test")
    composite = CompositeModelDiscoveryProvider((omp, codex))

    assert composite._provider("OMP") is omp
    assert composite._provider("codex") is codex
    with pytest.raises(NotImplementedError, match="No model catalog provider"):
        composite.list_models("hermes")
    with pytest.raises(ValueError, match="Duplicate model discovery provider"):
        CompositeModelDiscoveryProvider((omp, omp))
