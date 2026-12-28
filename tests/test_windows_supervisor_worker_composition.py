from pathlib import Path

from core.orchestrator.database import DatabaseRuntime, DatabaseSettings
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_supervisor_composition import WindowsSupervisorRootTrust
from integrations.windows_supervisor_deployment import WindowsSupervisorDeploymentConfig
from integrations.windows_supervisor_worker_composition import (
    build_installed_windows_supervisor_worker_composition,
)


def test_installed_worker_composition_shares_database_and_enables_both_reconnectors(
    tmp_path, monkeypatch,
):
    import sys
    import integrations.windows_supervisor_worker_composition as composition_module

    database = DatabaseRuntime(
        settings=DatabaseSettings(
            backend="postgresql", schema="public", connection_profile="pg0",
        ),
        connection_factory=lambda settings, *, purpose: None,
    )
    parent = tmp_path / "trusted"
    root = parent / "supervisor-root"
    parent.mkdir()
    root.mkdir()
    trust = WindowsSupervisorRootTrust(
        root_id="root-a",
        parent_path=parent,
        root_path=root,
        parent_identity=WindowsDirectoryIdentity(123, 456),
        parent_dacl_sddl="D:P(A;;FA;;;SY)",
        attestation_file_dacl_sddl="D:P(A;;FA;;;SY)",
    )
    deployment = WindowsSupervisorDeploymentConfig(
        config_root=tmp_path,
        roots=(trust,),
    )
    launchers = []
    reconnectors = []
    recoveries = []

    class LaunchProvider:
        def __init__(self, **kwargs):
            self._harness_id = kwargs["harness_id"]
            self.kwargs = kwargs
            launchers.append(self)

        def __call__(self, *_args):
            raise AssertionError("launch must not run during composition")

    class ReconnectProvider:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            reconnectors.append(self)

        def reconnect(self, **_kwargs):
            raise AssertionError("reconnect must not run during composition")

    class AckRecovery:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            recoveries.append(self)

        def recover_pending(self):
            return None

    monkeypatch.setattr(
        composition_module, "WindowsSupervisorDetachedLaunchProvider", LaunchProvider,
    )
    monkeypatch.setattr(
        composition_module, "WindowsSupervisorLiveReconnectProvider", ReconnectProvider,
    )
    monkeypatch.setattr(
        composition_module, "WindowsSupervisorPendingAckRecovery", AckRecovery,
    )
    venv_python = tmp_path / "venv" / "Scripts" / "python.exe"
    base_python = tmp_path / "base" / "python.exe"
    site_packages = tmp_path / "venv" / "Lib" / "site-packages"
    site_packages.mkdir(parents=True)
    monkeypatch.setattr(sys, "executable", str(venv_python))
    monkeypatch.setattr(sys, "_base_executable", str(base_python), raising=False)
    monkeypatch.setenv("FRANKENSTEIN_LOCAL_MODEL_ID", "local/explicit-model")

    result = build_installed_windows_supervisor_worker_composition(
        database=database,
        deployment=deployment,
        worker_id="worker-a",
        root_id="root-a",
        deployment_config_path=tmp_path / "supervisor.json",
        trusted_directory_identity=WindowsDirectoryIdentity(123, 456),
        trusted_directory_dacl_sddl="D:P(A;;FA;;;SY)",
        trusted_file_dacl_sddl="D:P(A;;FA;;;SY)",
        database_config_root=tmp_path / "database-config",
        supervisor_working_directory=tmp_path,
        enable_local_model_inference=True,
    )

    assert {provider._harness_id for provider in launchers} == {"hermes", "omp"}
    assert all(provider.kwargs["deployment"] is deployment for provider in launchers)
    assert all(provider.kwargs["worker_id"] == "worker-a" for provider in launchers)
    assert all(
        provider.kwargs["supervisor_command"][0] == str(base_python.resolve())
        and "-m" in provider.kwargs["supervisor_command"]
        and "integrations.windows_supervisor_python_bootstrap"
        in provider.kwargs["supervisor_command"]
        and str(site_packages.resolve()) in provider.kwargs["supervisor_command"]
        for provider in launchers
    )
    assert all(
        str(site_packages.resolve()) in provider.kwargs["supervisor_environment"]["PYTHONPATH"]
        and str(tmp_path.resolve()) in provider.kwargs["supervisor_environment"]["PYTHONPATH"]
        for provider in launchers
    )
    assert all(
        provider.kwargs["supervisor_environment"]["FRANKENSTEIN_LOCAL_MODEL_ID"]
        == "local/explicit-model"
        for provider in launchers
    )
    assert all(
        "--deployment-config" in provider.kwargs["supervisor_command"]
        and "--database-config-root" in provider.kwargs["supervisor_command"]
        and "--database-schema" in provider.kwargs["supervisor_command"]
        and database.settings.schema in provider.kwargs["supervisor_command"]
        and "--trusted-directory-volume-serial" in provider.kwargs["supervisor_command"]
        and "--enable-local-model-inference" in provider.kwargs["supervisor_command"]
        for provider in launchers
    )
    assert len(reconnectors) == 1
    assert reconnectors[0].kwargs == {
        "database": database,
        "deployment": deployment,
    }
    assert len(recoveries) == 1
    assert recoveries[0].kwargs == {
        "database": database,
        "deployment": deployment,
    }
    assert result.startup_recovery == recoveries[0].recover_pending
    assert result.harness_registry.completion_store is not None
    assert callable(result.harness_registry.completion_store.persist_intent)
    assert result.live_reconnect_provider is reconnectors[0]
    assert result.harness_registry.get_adapter("hermes").recovery_capabilities
    assert result.harness_registry.get_adapter("omp").recovery_capabilities
    from integrations.codex import CodexAdapter
    assert (
        result.harness_registry.get_adapter("codex").recovery_capabilities
        == CodexAdapter().recovery_capabilities
    )
