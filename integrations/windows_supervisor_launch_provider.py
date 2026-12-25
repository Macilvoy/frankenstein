"""Deployment-owned launcher for detached Windows harness executions.

The provider binds each harness invocation to a preconfigured trusted root,
constructs the one-shot bootstrap payload, and completes the restricted-pipe
readiness handshake. It never derives root trust from task metadata.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from integrations.credential_runtime import build_subprocess_environment
from integrations.contracts import HarnessExecutionRequest
from integrations.windows_supervisor_adapter import (
    DetachedSupervisorLaunch,
    complete_detached_supervisor_launch,
)
from integrations.windows_supervisor_bootstrap import SupervisorBootstrapRequest
from integrations.windows_supervisor_deployment import WindowsSupervisorDeploymentConfig
from integrations.windows_supervisor_process_launcher import WindowsSupervisorProcessLauncher


class WindowsSupervisorLaunchProviderError(RuntimeError):
    """Deployment launch configuration or inputs are not trusted."""


@dataclass(frozen=True, slots=True)
class SupervisorChildEnvironment:
    """Ephemeral child environment and redaction material for one launch."""

    values: Mapping[str, str]
    redaction_profile: str = "default"
    redaction_material: Mapping[str, str] | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.values, Mapping):
            raise TypeError("values must be a mapping")
        if not isinstance(self.redaction_profile, str) or not self.redaction_profile:
            raise ValueError("redaction_profile is required")
        material = {} if self.redaction_material is None else self.redaction_material
        if not isinstance(material, Mapping):
            raise TypeError("redaction_material must be a mapping")
        for key, value in (*self.values.items(), *material.items()):
            if (not isinstance(key, str) or not key or "\x00" in key
                    or not isinstance(value, str) or not value or "\x00" in value):
                raise ValueError("environment and redaction values must be non-empty NUL-free strings")
        object.__setattr__(self, "values", dict(self.values))
        object.__setattr__(self, "redaction_material", dict(material))


def _minimal_supervisor_environment() -> dict[str, str]:
    names = (
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA",
        "APPDATA", "PROGRAMDATA", "USERPROFILE", "PATHEXT", "COMSPEC",
    )
    return {
        name: value for name in names
        if isinstance((value := os.environ.get(name)), str)
    }


class WindowsSupervisorDetachedLaunchProvider:
    """Callable launch provider shared by HermesAdapter and OmpAdapter.

    The supervisor executable, root selector, worker identity, and trusted
    deployment config are deployment-owned. Harness command/cwd and task
    identity come from the already validated HarnessExecutionRequest.
    """

    def __init__(
        self,
        *,
        deployment: WindowsSupervisorDeploymentConfig,
        root_id: str,
        worker_id: str,
        harness_id: str,
        supervisor_command: Sequence[str],
        supervisor_working_directory: str | Path,
        output_limit_bytes: int = 64 * 1024 * 1024,
        child_environment_provider: Callable[
            [HarnessExecutionRequest, str], SupervisorChildEnvironment
        ] | None = None,
        supervisor_environment: Mapping[str, str] | None = None,
        launcher: Any | None = None,
        api_factory: Any | None = None,
        readiness_timeout_seconds: float = 30.0,
    ) -> None:
        if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
            raise TypeError("deployment must be a trusted WindowsSupervisorDeploymentConfig")
        if deployment.resolve_root(root_id) is None:
            raise WindowsSupervisorLaunchProviderError("Selected supervision root is not configured.")
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id is required")
        if not isinstance(harness_id, str) or not harness_id.strip():
            raise ValueError("harness_id is required")
        if (isinstance(supervisor_command, (str, bytes)) or not isinstance(supervisor_command, Sequence)
                or not supervisor_command or any(not isinstance(x, str) or not x for x in supervisor_command)):
            raise ValueError("supervisor_command must be a non-empty argument sequence")
        executable = Path(supervisor_command[0])
        if not executable.is_absolute():
            raise ValueError("supervisor executable must be an absolute path")
        supervisor_cwd = Path(supervisor_working_directory)
        if not supervisor_cwd.is_absolute():
            raise ValueError("supervisor_working_directory must be absolute")
        if type(output_limit_bytes) is not int or not 1 <= output_limit_bytes <= 1_073_741_824:
            raise ValueError("output_limit_bytes is outside the supported range")
        if not 0 < readiness_timeout_seconds <= 300:
            raise ValueError("readiness_timeout_seconds must be between 0 and 300")
        if child_environment_provider is not None and not callable(child_environment_provider):
            raise TypeError("child_environment_provider must be callable")
        env = _minimal_supervisor_environment() if supervisor_environment is None else dict(supervisor_environment)
        if any(not isinstance(k, str) or not k or "=" in k or "\x00" in k
               or not isinstance(v, str) or "\x00" in v for k, v in env.items()):
            raise ValueError("supervisor_environment contains an invalid entry")

        self._deployment = deployment
        self._root_id = root_id
        self._worker_id = worker_id
        self._harness_id = harness_id
        self._supervisor_command = tuple(supervisor_command)
        self._supervisor_cwd = str(supervisor_cwd)
        self._output_limit_bytes = output_limit_bytes
        self._child_environment_provider = child_environment_provider
        self._supervisor_environment = env
        self._launcher = launcher or WindowsSupervisorProcessLauncher()
        self._api_factory = api_factory
        self._readiness_timeout_seconds = float(readiness_timeout_seconds)

    def __call__(
        self,
        request: HarnessExecutionRequest,
        command: tuple[str, ...],
        cwd: str,
    ) -> DetachedSupervisorLaunch:
        if not isinstance(request, HarnessExecutionRequest):
            raise TypeError("request must be a HarnessExecutionRequest")
        if request.prepared_credentials is not None:
            # Credential transfer remains opt-in until the deployment's
            # credential broker can export both values and matching redaction
            # material through an explicitly authorized provider.
            request.prepared_credentials.close()
            raise WindowsSupervisorLaunchProviderError(
                "Prepared credentials require the deployment credential-transfer provider."
            )
        if request.metadata.get("harness_id", self._harness_id) != self._harness_id:
            raise WindowsSupervisorLaunchProviderError("Harness identity does not match the configured provider.")
        if self._deployment.resolve_root(self._root_id) is None:
            raise WindowsSupervisorLaunchProviderError("Configured supervision root is no longer available.")
        if not isinstance(cwd, str) or not Path(cwd).is_absolute():
            raise WindowsSupervisorLaunchProviderError("Harness working directory must be absolute.")
        if not isinstance(command, tuple) or not command or any(not isinstance(x, str) or not x for x in command):
            raise WindowsSupervisorLaunchProviderError("Harness command is invalid.")

        if self._child_environment_provider is None:
            values, redactor = build_subprocess_environment(None, harness_id=self._harness_id)
            if redactor is not None:
                redactor.abort()
            child = SupervisorChildEnvironment(values)
        else:
            child = self._child_environment_provider(request, self._harness_id)
            if not isinstance(child, SupervisorChildEnvironment):
                raise WindowsSupervisorLaunchProviderError(
                    "Child environment provider returned an invalid result."
                )

        bootstrap = SupervisorBootstrapRequest(
            nonce=str(uuid4()),
            parent_pid=os.getpid(),
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            harness_id=self._harness_id,
            worker_id=self._worker_id,
            root_id=self._root_id,
            command=command,
            working_directory=cwd,
            environment=child.values,
            output_limit_bytes=self._output_limit_bytes,
            redaction_profile=child.redaction_profile,
            redaction_material=child.redaction_material or {},
        )
        native = self._launcher.launch(
            bootstrap,
            supervisor_command=self._supervisor_command,
            working_directory=self._supervisor_cwd,
            environment=self._supervisor_environment,
        )
        launch = complete_detached_supervisor_launch(
            native,
            timeout_seconds=self._readiness_timeout_seconds,
            api_factory=self._api_factory,
        )
        if isinstance(launch, DetachedSupervisorLaunch):
            return replace(launch, root_id=self._root_id)
        return launch

