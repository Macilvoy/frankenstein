from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from core.orchestrator.database import DatabaseRuntime
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_supervisor_bootstrap import SupervisorBootstrapRequest
from integrations.windows_supervisor_composition import (
    WindowsSupervisorCompositionError,
    WindowsSupervisorRootTrust,
    configured_lifecycle_factory,
)


def make_request(**overrides):
    values = {
        "nonce": str(uuid.uuid4()),
        "parent_pid": 1234,
        "task_id": "11111111-1111-4111-8111-111111111111",
        "attempt_id": "22222222-2222-4222-8222-222222222222",
        "harness_id": "hermes",
        "worker_id": "frankenstein-worker-01",
        "root_id": "worker-supervision-root",
        "command": (r"C:\Tools\hermes.exe", "--prompt", "private prompt"),
        "working_directory": r"C:\Projects\TrendScope",
        "environment": {"PATH": r"C:\Windows"},
        "output_limit_bytes": 1_000_000,
        "redaction_profile": "hermes-default",
        "redaction_material": {"api-token": "ephemeral-secret"},
    }
    values.update(overrides)
    return SupervisorBootstrapRequest(**values)


def make_trust(**overrides):
    values = {
        "root_id": "worker-supervision-root",
        "parent_path": Path(r"C:\ProgramData\Frankenstein"),
        "root_path": Path(r"C:\ProgramData\Frankenstein\supervision"),
        "parent_identity": WindowsDirectoryIdentity(7, 42),
        "parent_dacl_sddl": "D:P(A;;FA;;;S-1-5-18)",
        "attestation_file_dacl_sddl": "D:P(A;;FA;;;S-1-5-18)",
    }
    values.update(overrides)
    return WindowsSupervisorRootTrust(**values)


def test_root_trust_requires_direct_child_and_absolute_paths():
    with pytest.raises(ValueError, match="direct child"):
        make_trust(root_path=Path(r"C:\ProgramData\Other\supervision"))
    with pytest.raises(ValueError, match="absolute"):
        make_trust(parent_path=Path("relative"))


def test_configured_factory_resolves_only_deployment_owned_dependencies(monkeypatch):
    import integrations.windows_supervisor_composition as composition

    request = make_request()
    trust = make_trust()
    database = object.__new__(DatabaseRuntime)
    redactor_factory = lambda: object()
    calls = []

    def build(received, **kwargs):
        calls.append((received, kwargs))
        return "detached-host"

    monkeypatch.setattr(composition, "build_detached_supervisor_host", build)
    factory = configured_lifecycle_factory(
        root_trust_resolver=lambda root_id: trust if root_id == trust.root_id else None,
        database_factory=lambda: database,
        user_sid_provider=lambda: "S-1-5-21-100",
        redactor_factory_resolver=lambda profile, material: (
            redactor_factory
            if profile == "hermes-default" and material == {"api-token": "ephemeral-secret"}
            else None
        ),
    )

    assert factory(request) == "detached-host"
    assert len(calls) == 1
    received, kwargs = calls[0]
    assert received is request
    assert kwargs["root_trust"] is trust
    assert kwargs["database"] is database
    assert kwargs["user_sid"] == "S-1-5-21-100"
    assert kwargs["redactor_factory_resolver"]("hermes-default", request.redaction_material) is redactor_factory


def test_configured_factory_passes_task_attempt_broker_factory_without_bootstrap_payload():
    import integrations.windows_supervisor_composition as composition

    request = make_request()
    trust = make_trust()
    database = object.__new__(DatabaseRuntime)
    broker_factory = lambda task_id, attempt_id: object()
    observed = {}

    def build(received, **kwargs):
        observed.update(kwargs)
        return "host"

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(composition, "build_detached_supervisor_host", build)
    try:
        factory = configured_lifecycle_factory(
            root_trust_resolver=lambda _root_id: trust,
            database_factory=lambda: database,
            user_sid_provider=lambda: "S-1-5-21-100",
            redactor_factory_resolver=lambda *_args: lambda: object(),
            broker_invocation_service_factory=broker_factory,
        )
        assert factory(request) == "host"
        assert observed["broker_invocation_service_factory"] is broker_factory
    finally:
        monkeypatch.undo()


def test_configured_factory_rejects_non_callable_broker_factory():
    with pytest.raises(TypeError, match="broker_invocation_service_factory"):
        configured_lifecycle_factory(
            root_trust_resolver=lambda _root_id: make_trust(),
            database_factory=lambda: object.__new__(DatabaseRuntime),
            user_sid_provider=lambda: "S-1-5-21-100",
            redactor_factory_resolver=lambda *_args: lambda: object(),
            broker_invocation_service_factory=object(),
        )


def test_configured_factory_rejects_unconfigured_root_before_build(monkeypatch):
    import integrations.windows_supervisor_composition as composition

    def unexpected_build(*_args, **_kwargs):
        raise AssertionError("composition must not start for an unknown root")

    monkeypatch.setattr(composition, "build_detached_supervisor_host", unexpected_build)
    factory = configured_lifecycle_factory(
        root_trust_resolver=lambda _root_id: None,
        database_factory=lambda: object.__new__(DatabaseRuntime),
        user_sid_provider=lambda: "S-1-5-21-100",
        redactor_factory_resolver=lambda *_args: lambda: object(),
    )
    with pytest.raises(WindowsSupervisorCompositionError, match="root resolver"):
        factory(make_request())

def test_configured_bootstrap_bridge_invokes_real_entrypoint_with_trusted_factory(monkeypatch):
    import integrations.windows_supervisor_composition as composition

    observed = {}
    sentinel = object()

    def fake_entrypoint(**kwargs):
        observed.update(kwargs)
        return sentinel

    monkeypatch.setattr(
        "integrations.windows_supervisor_entrypoint.run_supervisor_bootstrap",
        fake_entrypoint,
    )
    result = composition.run_configured_supervisor_bootstrap(
        root_trust_resolver=lambda _root_id: make_trust(),
        database_factory=lambda: object.__new__(DatabaseRuntime),
        user_sid_provider=lambda: "S-1-5-21-100",
        redactor_factory_resolver=lambda *_args: lambda: object(),
        environ={"BOOTSTRAP": "test"},
        process_api="process-api",
        pipe_api="pipe-api",
    )

    assert result is sentinel
    assert callable(observed["lifecycle_factory"])
    assert observed["environ"] == {"BOOTSTRAP": "test"}
    assert observed["process_api"] == "process-api"
    assert observed["pipe_api"] == "pipe-api"



def test_configured_factory_passes_inference_handler_and_pipe_api_as_trusted_dependencies(monkeypatch):
    import integrations.windows_supervisor_composition as composition

    request = make_request()
    trust = make_trust()
    database = object.__new__(DatabaseRuntime)
    handler_factory = lambda task_id, attempt_id, harness_id, execution_id: object()
    pipe_api_factory = lambda: object()
    observed = {}

    def build(received, **kwargs):
        observed.update(kwargs)
        return "host"

    monkeypatch.setattr(composition, "build_detached_supervisor_host", build)
    factory = configured_lifecycle_factory(
        root_trust_resolver=lambda _root_id: trust,
        database_factory=lambda: database,
        user_sid_provider=lambda: "S-1-5-21-100",
        redactor_factory_resolver=lambda *_args: lambda: object(),
        inference_frame_handler_factory=handler_factory,
        inference_pipe_api_factory=pipe_api_factory,
    )

    assert factory(request) == "host"
    assert observed["inference_frame_handler_factory"] is handler_factory
    assert observed["inference_pipe_api_factory"] is pipe_api_factory


def test_configured_factory_rejects_non_callable_inference_provider():
    with pytest.raises(TypeError, match="inference_frame_handler_factory"):
        configured_lifecycle_factory(
            root_trust_resolver=lambda _root_id: make_trust(),
            database_factory=lambda: object.__new__(DatabaseRuntime),
            user_sid_provider=lambda: "S-1-5-21-100",
            redactor_factory_resolver=lambda *_args: lambda: object(),
            inference_frame_handler_factory=object(),
        )
