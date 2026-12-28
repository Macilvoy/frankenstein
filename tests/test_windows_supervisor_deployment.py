from __future__ import annotations

import json
from pathlib import Path

import pytest

from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_supervisor_composition import WindowsSupervisorRootTrust
from integrations.windows_supervisor_deployment import (
    WindowsSupervisorDeploymentConfig,
    WindowsSupervisorDeploymentError,
    deployment_config_from_data,
    _redactor_factory,
)


def root_record(**overrides):
    value = {
        "root_id": "worker-supervision-root",
        "parent_path": r"C:\ProgramData\Frankenstein",
        "root_path": r"C:\ProgramData\Frankenstein\supervision",
        "parent_identity": {"volume_serial_number": 7, "file_index": 42},
        "parent_dacl_sddl": "D:P(A;;FA;;;S-1-5-18)",
        "attestation_file_dacl_sddl": "D:P(A;;FA;;;S-1-5-18)",
    }
    value.update(overrides)
    return value


def deployment_data(**overrides):
    value = {
        "version": 1,
        "config_root": r"C:\ProgramData\Frankenstein\config",
        "roots": [root_record()],
    }
    value.update(overrides)
    return value


def test_deployment_config_builds_installer_owned_root_trust():
    config = deployment_config_from_data(deployment_data())

    assert config.config_root == Path(r"C:\ProgramData\Frankenstein\config")
    trust = config.resolve_root("worker-supervision-root")
    assert isinstance(trust, WindowsSupervisorRootTrust)
    assert trust.parent_identity == WindowsDirectoryIdentity(7, 42)
    assert config.resolve_root("unknown") is None


@pytest.mark.parametrize("change", [
    {"version": 2},
    {"extra": True},
    {"roots": []},
    {"roots": [root_record(), root_record()]},
    {"roots": [root_record(extra=True)]},
    {"roots": [root_record(parent_identity={"volume_serial_number": 7})]},
    {"config_root": "relative"},
])
def test_deployment_config_rejects_invalid_or_ambiguous_trust_data(change):
    data = deployment_data()
    data.update(change)
    with pytest.raises(WindowsSupervisorDeploymentError):
        deployment_config_from_data(data)


def test_redactor_provider_registers_only_ephemeral_material():
    factory = _redactor_factory("hermes-default", {"token": "secret-value"})
    redactor = factory()

    assert redactor.redact_text("authorization=secret-value") == "authorization=[REDACTED]"


def test_redactor_provider_rejects_empty_or_non_text_material():
    with pytest.raises(WindowsSupervisorDeploymentError):
        _redactor_factory("profile", {"token": ""})
    with pytest.raises(WindowsSupervisorDeploymentError):
        _redactor_factory("profile", {"token": 123})


def test_duplicate_json_fields_are_rejected():
    from integrations.windows_supervisor_deployment import _reject_duplicate_pairs

    with pytest.raises(ValueError, match="Duplicate"):
        json.loads('{"version":1,"version":1}', object_pairs_hook=_reject_duplicate_pairs)

def test_trusted_config_loader_uses_verified_directory_and_relative_file_handle(tmp_path, monkeypatch):
    import os
    import integrations.windows_supervisor_deployment as deployment_module

    config_path = tmp_path / "windows-supervisor.json"
    config_path.write_text(json.dumps(deployment_data(config_root=str(tmp_path))), encoding="utf-8")
    directory_handle = type("Handle", (), {"closed": False, "close": lambda self: setattr(self, "closed", True)})()
    file_handle = type("Handle", (), {"closed": False, "close": lambda self: setattr(self, "closed", True)})()
    opened = {}

    def anchored(path, adapter, *, read_only):
        opened["directory"] = path
        opened["read_only"] = read_only
        return directory_handle

    class Adapter:
        def handle_is_directory(self, handle):
            return handle is directory_handle

        def handle_is_reparse_point(self, handle):
            return False

        def handle_identity(self, handle):
            return WindowsDirectoryIdentity(9, 99)

        def read_handle_dacl_sddl(self, handle):
            return "D:P(A;;FA;;;S-1-5-18)"

        def open_file_child(self, parent, name, *, desired_access):
            assert parent is directory_handle
            assert name == config_path.name
            opened["access"] = desired_access
            return file_handle

        def file_handle_is_reparse_point(self, handle):
            return False

        def file_handle_is_regular(self, handle):
            return True

        def read_file_handle_dacl_sddl(self, handle):
            return "D:P(A;;FA;;;S-1-5-18)"

        def file_handle_open_fd(self, handle, flags):
            return os.open(config_path, flags)

    monkeypatch.setattr(deployment_module, "open_directory_anchored", anchored)
    config = deployment_module.load_trusted_deployment_config(
        config_path,
        trusted_directory_identity=WindowsDirectoryIdentity(9, 99),
        trusted_directory_dacl_sddl="D:P(A;;FA;;;S-1-5-18)",
        trusted_file_dacl_sddl="D:P(A;;FA;;;S-1-5-18)",
        adapter=Adapter(),
    )

    assert config.resolve_root("worker-supervision-root") is not None
    assert opened["directory"] == tmp_path
    assert opened["read_only"] is True
    assert opened["access"] & 0x80000000
    assert directory_handle.closed and file_handle.closed


def test_trusted_config_loader_rejects_changed_directory_identity(tmp_path, monkeypatch):
    import integrations.windows_supervisor_deployment as deployment_module

    config_path = tmp_path / "windows-supervisor.json"
    config_path.write_text(json.dumps(deployment_data()), encoding="utf-8")
    handle = type("Handle", (), {"close": lambda self: None})()
    monkeypatch.setattr(deployment_module, "open_directory_anchored", lambda *_a, **_k: handle)

    class Adapter:
        def handle_is_directory(self, _handle): return True
        def handle_is_reparse_point(self, _handle): return False
        def handle_identity(self, _handle): return WindowsDirectoryIdentity(1, 2)
        def read_handle_dacl_sddl(self, _handle): return "D:P(A;;FA;;;S-1-5-18)"

    with pytest.raises(WindowsSupervisorDeploymentError, match="identity changed"):
        deployment_module.load_trusted_deployment_config(
            config_path,
            trusted_directory_identity=WindowsDirectoryIdentity(9, 99),
            trusted_directory_dacl_sddl="D:P(A;;FA;;;S-1-5-18)",
            trusted_file_dacl_sddl="D:P(A;;FA;;;S-1-5-18)",
            adapter=Adapter(),
        )


def test_installed_ack_recovery_factory_builds_worker_startup_callback(monkeypatch):
    import sys
    import types
    import integrations.windows_supervisor_deployment as deployment_module

    deployment = deployment_config_from_data(deployment_data())
    database = object()
    calls = {}

    core_bootstrap = types.ModuleType("core.orchestrator.bootstrap")
    def create_database(*, config_root):
        calls["config_root"] = config_root
        return database
    core_bootstrap.create_local_database_runtime = create_database
    # Use an explicit factory to avoid replacing the actual package hierarchy.
    monkeypatch.setattr(
        deployment_module,
        "WindowsSupervisorDeploymentConfig",
        WindowsSupervisorDeploymentConfig,
    )
    monkeypatch.setitem(sys.modules, "core.orchestrator.bootstrap", core_bootstrap)

    class Recovery:
        def __init__(self, **kwargs):
            calls["recovery"] = kwargs
            self.recover_pending = lambda: "recovered"

    recovery_module = types.ModuleType("integrations.windows_supervisor_ack_recovery")
    recovery_module.WindowsSupervisorPendingAckRecovery = Recovery
    monkeypatch.setitem(sys.modules, "integrations.windows_supervisor_ack_recovery", recovery_module)

    service = deployment_module.create_installed_supervisor_ack_recovery(
        deployment=deployment,
        adapter_factory="adapter",
        api_factory="api",
        process_inspector="inspector",
    )

    assert service.recover_pending() == "recovered"
    assert calls["config_root"] == deployment.config_root
    assert calls["recovery"] == {
        "database": database,
        "deployment": deployment,
        "adapter_factory": "adapter",
        "api_factory": "api",
        "process_inspector": "inspector",
    }


def test_installed_live_reconnect_factory_builds_provider_from_verified_deployment(monkeypatch):
    import sys
    import types
    import integrations.windows_supervisor_deployment as deployment_module

    deployment = deployment_config_from_data(deployment_data())
    database = object()
    calls = {}
    core_bootstrap = types.ModuleType("core.orchestrator.bootstrap")
    def create_database(*, config_root):
        calls["config_root"] = config_root
        return database
    core_bootstrap.create_local_database_runtime = create_database
    monkeypatch.setitem(sys.modules, "core.orchestrator.bootstrap", core_bootstrap)

    class Provider:
        def __init__(self, **kwargs):
            calls["provider"] = kwargs

    reconnect_module = types.ModuleType("integrations.windows_supervisor_ack_recovery")
    reconnect_module.WindowsSupervisorLiveReconnectProvider = Provider
    monkeypatch.setitem(sys.modules, "integrations.windows_supervisor_ack_recovery", reconnect_module)

    provider = deployment_module.create_installed_supervisor_live_reconnect_provider(
        deployment=deployment, adapter_factory="adapter", api_factory="api",
        process_inspector="inspector",
    )

    assert isinstance(provider, Provider)
    assert calls["config_root"] == deployment.config_root
    assert calls["provider"] == {
        "database": database, "deployment": deployment,
        "adapter_factory": "adapter", "api_factory": "api",
        "process_inspector": "inspector",
    }



def test_installed_project_github_broker_factory_builds_persisted_repository_callback(monkeypatch):
    import sys
    import types
    import core.credentials.broker_github as broker_module
    import integrations.windows_supervisor_deployment as deployment_module

    deployment = deployment_config_from_data(deployment_data())
    database = object()
    operations = {"project-1": object()}
    calls = {}

    core_bootstrap = types.ModuleType("core.orchestrator.bootstrap")
    def create_database(*, config_root):
        calls["config_root"] = config_root
        return database
    core_bootstrap.create_local_database_runtime = create_database
    repositories = types.ModuleType("core.orchestrator.repositories")

    class Repository:
        def __init__(self, configured):
            calls["database"] = configured

    repositories.PostgresTaskRepository = Repository
    monkeypatch.setitem(sys.modules, "core.orchestrator.bootstrap", core_bootstrap)
    monkeypatch.setitem(sys.modules, "core.orchestrator.repositories", repositories)

    callback = lambda task_id, attempt_id: (task_id, attempt_id)
    def compose(**kwargs):
        calls["composition"] = kwargs
        return callback

    monkeypatch.setattr(
        broker_module,
        "create_project_bound_github_repository_metadata_invocation_service_factory",
        compose,
        raising=False,
    )
    factory = deployment_module.create_installed_supervisor_project_github_broker_factory(
        deployment=deployment,
        operations_by_project=operations,
        requester_id="frankenstein-worker",
    )

    assert factory("task-1", "attempt-1") == ("task-1", "attempt-1")
    assert calls["config_root"] == deployment.config_root
    assert calls["database"] is database
    assert calls["composition"]["operations_by_project"] is operations
    assert calls["composition"]["repository"].__class__ is Repository
    assert calls["composition"]["requester_id"] == "frankenstein-worker"



def test_installed_supervisor_bootstrap_enables_local_gateway_only_on_explicit_opt_in(
    monkeypatch,
):
    import sys
    import types
    import integrations.local_model_inference_gateway as gateway_module
    import integrations.windows_supervisor_deployment as deployment_module

    deployment = deployment_config_from_data(deployment_data())
    database = object()
    calls = {}
    core_bootstrap = types.ModuleType("core.orchestrator.bootstrap")
    core_bootstrap.create_local_database_runtime = lambda *, config_root: database
    monkeypatch.setitem(sys.modules, "core.orchestrator.bootstrap", core_bootstrap)

    handler_factory = lambda *_args: object()
    monkeypatch.setattr(
        gateway_module,
        "create_local_model_inference_handler_factory",
        lambda: handler_factory,
    )

    def run_configured(**kwargs):
        calls.update(kwargs)
        return "started"

    monkeypatch.setattr(
        deployment_module,
        "run_configured_supervisor_bootstrap",
        run_configured,
    )

    result = deployment_module.run_installed_supervisor_bootstrap(
        deployment=deployment,
        enable_local_model_inference=True,
        environ={},
    )

    assert result == "started"
    assert calls["inference_frame_handler_factory"] is handler_factory
    assert calls["root_trust_resolver"] == deployment.resolve_root


def test_installed_supervisor_bootstrap_keeps_local_gateway_disabled_by_default(
    monkeypatch,
):
    import sys
    import types
    import integrations.windows_supervisor_deployment as deployment_module

    deployment = deployment_config_from_data(deployment_data())
    core_bootstrap = types.ModuleType("core.orchestrator.bootstrap")
    core_bootstrap.create_local_database_runtime = lambda *, config_root: object()
    monkeypatch.setitem(sys.modules, "core.orchestrator.bootstrap", core_bootstrap)
    calls = {}
    monkeypatch.setattr(
        deployment_module,
        "run_configured_supervisor_bootstrap",
        lambda **kwargs: calls.update(kwargs) or "started",
    )

    result = deployment_module.run_installed_supervisor_bootstrap(
        deployment=deployment,
        environ={},
    )

    assert result == "started"
    assert calls["inference_frame_handler_factory"] is None


def test_installed_supervisor_bootstrap_rejects_conflicting_inference_factories():
    import integrations.windows_supervisor_deployment as deployment_module

    deployment = deployment_config_from_data(deployment_data())
    with pytest.raises(
        deployment_module.WindowsSupervisorDeploymentError,
        match="conflicts",
    ):
        deployment_module.run_installed_supervisor_bootstrap(
            deployment=deployment,
            inference_frame_handler_factory=lambda *_args: object(),
            enable_local_model_inference=True,
            environ={},
        )
