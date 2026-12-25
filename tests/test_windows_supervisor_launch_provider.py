from pathlib import Path
from uuid import uuid4

import pytest

import integrations.windows_supervisor_launch_provider as provider_module
from integrations.contracts import HarnessExecutionRequest
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_supervisor_composition import WindowsSupervisorRootTrust
from integrations.windows_supervisor_deployment import WindowsSupervisorDeploymentConfig
from integrations.windows_supervisor_launch_provider import (
    SupervisorChildEnvironment,
    WindowsSupervisorDetachedLaunchProvider,
    WindowsSupervisorLaunchProviderError,
)


def _deployment(tmp_path):
    parent = Path(r"C:\\ProgramData\\Frankenstein")
    root = parent / "supervision"
    trust = WindowsSupervisorRootTrust(
        root_id="worker-root",
        parent_path=parent,
        root_path=root,
        parent_identity=WindowsDirectoryIdentity(7, 42),
        parent_dacl_sddl="D:P(A;;FA;;;S-1-5-18)",
        attestation_file_dacl_sddl="D:P(A;;FA;;;S-1-5-18)",
    )
    return WindowsSupervisorDeploymentConfig(config_root=tmp_path.resolve(), roots=(trust,))


def _request(tmp_path, *, metadata=None):
    return HarnessExecutionRequest(
        task_id=str(uuid4()),
        attempt_id=str(uuid4()),
        role_id="implementer",
        prompt="run",
        metadata={"cwd": str(tmp_path.resolve()), **(metadata or {})},
    )


def test_child_environment_is_copied_and_rejects_invalid_secret_material():
    source = {"PATH": "C:\\Windows"}
    child = SupervisorChildEnvironment(source, redaction_material={"api": "secret"})
    source["PATH"] = "changed"

    assert child.values["PATH"] == "C:\\Windows"
    assert child.redaction_material == {"api": "secret"}
    with pytest.raises(ValueError):
        SupervisorChildEnvironment({"TOKEN": ""})


def test_provider_builds_bootstrap_and_completes_authenticated_handshake(tmp_path, monkeypatch):
    captured = {}
    sentinel = object()

    class Launcher:
        def launch(self, request, *, supervisor_command, working_directory, environment):
            captured.update(
                request=request,
                supervisor_command=supervisor_command,
                working_directory=working_directory,
                environment=environment,
            )
            return "native-launch"

    monkeypatch.setattr(
        provider_module, "complete_detached_supervisor_launch",
        lambda native, *, timeout_seconds, api_factory: (
            captured.update(native=native, timeout=timeout_seconds, api_factory=api_factory)
            or sentinel
        ),
    )
    api_factory = lambda: object()
    provider = WindowsSupervisorDetachedLaunchProvider(
        deployment=_deployment(tmp_path),
        root_id="worker-root",
        worker_id="frankenstein-worker-01",
        harness_id="hermes",
        supervisor_command=(r"C:\\Program Files\\Frankenstein\\supervisor.exe",),
        supervisor_working_directory=r"C:\\Program Files\\Frankenstein",
        child_environment_provider=lambda request, harness: SupervisorChildEnvironment(
            {"PATH": "C:\\Windows", "HARNESS": harness},
            redaction_profile="hermes-default",
            redaction_material={"api": "redact-me"},
        ),
        launcher=Launcher(),
        api_factory=api_factory,
        readiness_timeout_seconds=17,
    )

    result = provider(
        _request(tmp_path),
        (r"C:\\Tools\\hermes.exe", "chat", "-q", "run"),
        str(tmp_path.resolve()),
    )

    assert result is sentinel
    bootstrap = captured["request"]
    assert bootstrap.harness_id == "hermes"
    assert bootstrap.worker_id == "frankenstein-worker-01"
    assert bootstrap.root_id == "worker-root"
    assert bootstrap.command[0] == r"C:\\Tools\\hermes.exe"
    assert bootstrap.environment["HARNESS"] == "hermes"
    assert bootstrap.redaction_material == {"api": "redact-me"}
    assert captured["native"] == "native-launch"
    assert captured["timeout"] == 17
    assert captured["api_factory"] is api_factory


def test_provider_rejects_harness_identity_mismatch_before_launch(tmp_path):
    class Launcher:
        def launch(self, *_args, **_kwargs):
            raise AssertionError("launch must not be reached")

    provider = WindowsSupervisorDetachedLaunchProvider(
        deployment=_deployment(tmp_path),
        root_id="worker-root",
        worker_id="frankenstein-worker-01",
        harness_id="hermes",
        supervisor_command=(r"C:\\Program Files\\Frankenstein\\supervisor.exe",),
        supervisor_working_directory=r"C:\\Program Files\\Frankenstein",
        launcher=Launcher(),
    )

    with pytest.raises(WindowsSupervisorLaunchProviderError, match="Harness identity"):
        provider(
            _request(tmp_path, metadata={"harness_id": "omp"}),
            (r"C:\\Tools\\omp.exe",),
            str(tmp_path.resolve()),
        )


def test_provider_rejects_unconfigured_root(tmp_path):
    deployment = _deployment(tmp_path)
    with pytest.raises(WindowsSupervisorLaunchProviderError, match="not configured"):
        WindowsSupervisorDetachedLaunchProvider(
            deployment=deployment,
            root_id="untrusted-root",
            worker_id="frankenstein-worker-01",
            harness_id="hermes",
            supervisor_command=(r"C:\\Program Files\\Frankenstein\\supervisor.exe",),
            supervisor_working_directory=r"C:\\Program Files\\Frankenstein",
            launcher=object(),
        )
