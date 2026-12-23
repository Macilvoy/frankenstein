"""Complete installed-worker composition for detached Windows Hermes/OMP runs.

All providers share the same already-verified deployment and application
DatabaseRuntime. This module does not discover trust anchors or read deployment
files; the CLI/installer must verify those before calling it.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from core.orchestrator.database import DatabaseRuntime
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
from integrations.windows_supervisor_registry import build_windows_supervisor_harness_registry


@dataclass(frozen=True, slots=True)
class InstalledWindowsSupervisorWorkerComposition:
    """Registry and mandatory pre-readiness recovery callback for one worker."""

    harness_registry: HarnessRegistry
    startup_recovery: Any
    live_reconnect_provider: WindowsSupervisorLiveReconnectProvider


def build_installed_windows_supervisor_worker_composition(
    *,
    database: DatabaseRuntime,
    deployment: WindowsSupervisorDeploymentConfig,
    worker_id: str,
    root_id: str,
    supervisor_executable: str | Path | None = None,
    supervisor_working_directory: str | Path | None = None,
    hermes_executable: str | None = None,
    omp_executable: str | None = None,
    output_limit_bytes: int = 64 * 1024 * 1024,
) -> InstalledWindowsSupervisorWorkerComposition:
    """Compose detached launch, durable output, live reconnect, and ACK recovery.

    The supervisor command is the current Python interpreter running the
    installed package entrypoint. Prepared credentials remain rejected by the
    launch provider until an explicitly authorized credential-transfer provider
    is supplied; this helper never exports credentials implicitly.
    """
    if not isinstance(database, DatabaseRuntime):
        raise TypeError("database must be a DatabaseRuntime")
    if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
        raise TypeError("deployment must be a verified WindowsSupervisorDeploymentConfig")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id is required")
    if deployment.resolve_root(root_id) is None:
        raise ValueError("root_id is not present in the verified deployment")

    executable = Path(supervisor_executable or sys.executable).resolve()
    working_directory = Path(
        supervisor_working_directory or Path(__file__).resolve().parents[1]
    ).resolve()
    supervisor_command = (str(executable), "-m", "integrations.windows_supervisor_entrypoint")

    hermes_launch = WindowsSupervisorDetachedLaunchProvider(
        deployment=deployment,
        root_id=root_id,
        worker_id=worker_id,
        harness_id="hermes",
        supervisor_command=supervisor_command,
        supervisor_working_directory=working_directory,
        output_limit_bytes=output_limit_bytes,
    )
    omp_launch = WindowsSupervisorDetachedLaunchProvider(
        deployment=deployment,
        root_id=root_id,
        worker_id=worker_id,
        harness_id="omp",
        supervisor_command=supervisor_command,
        supervisor_working_directory=working_directory,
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
    return InstalledWindowsSupervisorWorkerComposition(
        harness_registry=registry,
        startup_recovery=ack_recovery.recover_pending,
        live_reconnect_provider=reconnect,
    )
