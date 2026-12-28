"""Complete installed-worker composition for detached Windows Hermes/OMP runs.

All providers share the same already-verified deployment and application
DatabaseRuntime. This module does not discover trust anchors or read deployment
files; the CLI/installer must verify those before calling it.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.orchestrator.database import DatabaseRuntime
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.registry import HarnessRegistry
from integrations.windows_supervisor_ack_recovery import (
    WindowsSupervisorLiveReconnectProvider,
    WindowsSupervisorPendingAckRecovery,
)
from integrations.windows_supervisor_deployment import WindowsSupervisorDeploymentConfig
from integrations.windows_supervisor_launch_provider import (
    WindowsSupervisorDetachedLaunchProvider,
)
from integrations.windows_supervisor_output_store import PostgresSupervisorOutputStore
from integrations.windows_supervisor_ack_outbox import PostgresSupervisorCompletionStore
from integrations.windows_supervisor_registry import build_windows_supervisor_harness_registry


@dataclass(frozen=True, slots=True)
class InstalledWindowsSupervisorWorkerComposition:
    """Registry and mandatory pre-readiness recovery callback for one worker."""

    harness_registry: HarnessRegistry
    startup_recovery: Any
    live_reconnect_provider: WindowsSupervisorLiveReconnectProvider


def _supervisor_python_environment(working_directory: Path) -> dict[str, str]:
    """Build the minimal child environment while preserving this interpreter's packages.

    A Windows venv's python.exe is a redirector. CreateProcessW must launch the
    base interpreter directly so the process that inherits the restricted pipe
    handles is also the process that consumes them and reports readiness.
    """
    names = (
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA",
        "APPDATA", "PROGRAMDATA", "USERPROFILE", "PATHEXT", "COMSPEC",
        "FRANKENSTEIN_LOCAL_MODEL_ID",
    )
    environment = {
        name: value for name in names
        if isinstance((value := os.environ.get(name)), str)
    }
    venv_root = Path(sys.executable).resolve().parent.parent
    site_packages = venv_root / "Lib" / "site-packages"
    python_paths = [str(working_directory)]
    if site_packages.is_dir():
        python_paths.insert(0, str(site_packages))
    inherited_pythonpath = os.environ.get("PYTHONPATH")
    if inherited_pythonpath:
        python_paths.append(inherited_pythonpath)
    environment["PYTHONPATH"] = os.pathsep.join(python_paths)
    return environment


def build_installed_windows_supervisor_worker_composition(
    *,
    database: DatabaseRuntime,
    deployment: WindowsSupervisorDeploymentConfig,
    worker_id: str,
    root_id: str,
    deployment_config_path: str | Path,
    trusted_directory_identity: WindowsDirectoryIdentity,
    trusted_directory_dacl_sddl: str,
    trusted_file_dacl_sddl: str,
    database_config_root: str | Path | None = None,
    supervisor_executable: str | Path | None = None,
    supervisor_working_directory: str | Path | None = None,
    hermes_executable: str | None = None,
    omp_executable: str | None = None,
    output_limit_bytes: int = 64 * 1024 * 1024,
    enable_local_model_inference: bool = False,
) -> InstalledWindowsSupervisorWorkerComposition:
    """Compose detached launch, durable output, live reconnect, and ACK recovery.

    The default supervisor executable is the base interpreter corresponding to
    the worker's Python environment, not the Windows venv redirector. The
    environment explicitly exposes that venv's site-packages and the package
    working directory. Local-model inference remains disabled unless the
    explicit enable_local_model_inference option is true; when enabled, the
    detached supervisor resolves the existing local-model credential lease and
    wraps the harness in the AppContainer-local HTTP bridge. Prepared
    credentials remain rejected by the launch provider; this helper never
    exports upstream credentials into a harness environment.
    """
    if not isinstance(database, DatabaseRuntime):
        raise TypeError("database must be a DatabaseRuntime")
    if type(enable_local_model_inference) is not bool:
        raise TypeError("enable_local_model_inference must be a bool")
    if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
        raise TypeError("deployment must be a verified WindowsSupervisorDeploymentConfig")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id is required")
    if deployment.resolve_root(root_id) is None:
        raise ValueError("root_id is not present in the verified deployment")

    config_path = Path(deployment_config_path)
    db_config_root = Path(database_config_root) if database_config_root is not None else deployment.config_root
    if not config_path.is_absolute() or not config_path.name:
        raise ValueError("deployment_config_path must be an absolute file path")
    if not db_config_root.is_absolute():
        raise ValueError("database_config_root must be absolute")
    if not isinstance(trusted_directory_identity, WindowsDirectoryIdentity):
        raise TypeError("trusted_directory_identity must be a WindowsDirectoryIdentity")
    if not trusted_directory_dacl_sddl or not trusted_file_dacl_sddl:
        raise ValueError("Installer-supplied deployment directory and file DACLs are required")

    executable = Path(
        supervisor_executable or getattr(sys, "_base_executable", sys.executable)
    ).resolve()
    working_directory = Path(
        supervisor_working_directory or Path(__file__).resolve().parents[1]
    ).resolve()
    venv_root = Path(sys.executable).resolve().parent.parent
    site_packages = venv_root / "Lib" / "site-packages"
    supervisor_command = (
        str(executable), "-m", "integrations.windows_supervisor_python_bootstrap",
        str(site_packages),
        "--deployment-config", str(config_path),
        "--database-config-root", str(db_config_root),
        "--database-schema", database.settings.schema,
        "--trusted-directory-volume-serial", str(trusted_directory_identity.volume_serial),
        "--trusted-directory-file-index", str(trusted_directory_identity.file_index),
        "--trusted-directory-dacl-sddl", trusted_directory_dacl_sddl,
        "--trusted-file-dacl-sddl", trusted_file_dacl_sddl,
    )
    supervisor_environment = _supervisor_python_environment(working_directory)
    if enable_local_model_inference:
        supervisor_command = (*supervisor_command, "--enable-local-model-inference")

    hermes_launch = WindowsSupervisorDetachedLaunchProvider(
        deployment=deployment,
        root_id=root_id,
        worker_id=worker_id,
        harness_id="hermes",
        supervisor_command=supervisor_command,
        supervisor_working_directory=working_directory,
        supervisor_environment=supervisor_environment,
        output_limit_bytes=output_limit_bytes,
    )
    omp_launch = WindowsSupervisorDetachedLaunchProvider(
        deployment=deployment,
        root_id=root_id,
        worker_id=worker_id,
        harness_id="omp",
        supervisor_command=supervisor_command,
        supervisor_working_directory=working_directory,
        supervisor_environment=supervisor_environment,
        output_limit_bytes=output_limit_bytes,
    )
    output_factory = lambda execution_id: PostgresSupervisorOutputStore(
        database, execution_id,
    )
    reconnect = WindowsSupervisorLiveReconnectProvider(
        database=database,
        deployment=deployment,
    )
    ack_recovery = WindowsSupervisorPendingAckRecovery(
        database=database,
        deployment=deployment,
    )
    registry = build_windows_supervisor_harness_registry(
        hermes_executable=hermes_executable,
        omp_executable=omp_executable,
        hermes_launch_provider=hermes_launch,
        omp_launch_provider=omp_launch,
        hermes_persistence_factory=output_factory,
        omp_persistence_factory=output_factory,
        hermes_reconnect_provider=reconnect,
        omp_reconnect_provider=reconnect,
    )
    registry.completion_store = PostgresSupervisorCompletionStore(database)
    return InstalledWindowsSupervisorWorkerComposition(
        harness_registry=registry,
        startup_recovery=ack_recovery.recover_pending,
        live_reconnect_provider=reconnect,
    )
