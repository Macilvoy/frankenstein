"""Installed Windows supervisor deployment configuration and providers.

The configuration file is read only after its containing directory and file
have been opened and checked against installer-supplied identity/DACL anchors.
It contains trust metadata, never credentials or bootstrap request material.
"""
from __future__ import annotations

import ctypes
import json
import os
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from core.orchestrator.database import DatabaseRuntime
from core.credentials.providers import CredentialValue
from core.credentials.redaction import SecretRedactor
from integrations.windows_acl import WindowsAclError, protected_dacl_sddl_matches
from integrations.windows_acl_handles import WindowsDirectoryIdentity, open_directory_anchored
from integrations.windows_acl_pywin32_handles import PyWin32WindowsHandleAclAdapter
from integrations.windows_supervisor_composition import (
    WindowsSupervisorRootTrust,
    run_configured_supervisor_bootstrap,
)


class WindowsSupervisorDeploymentError(RuntimeError):
    """Installed supervisor configuration is absent or not trusted."""


@dataclass(frozen=True, slots=True)
class WindowsSupervisorDeploymentConfig:
    config_root: Path
    roots: tuple[WindowsSupervisorRootTrust, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.config_root, Path) or not self.config_root.is_absolute():
            raise ValueError("config_root must be an absolute Path")
        if not self.roots or any(not isinstance(item, WindowsSupervisorRootTrust) for item in self.roots):
            raise ValueError("At least one valid trusted supervision root is required")
        ids = [item.root_id for item in self.roots]
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate supervision root identifiers are not allowed")

    def resolve_root(self, root_id: str) -> WindowsSupervisorRootTrust | None:
        return next((item for item in self.roots if item.root_id == root_id), None)


def _reject_duplicate_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate configuration field.")
        result[key] = value
    return result


def _exact_keys(value: Any, expected: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != expected:
        raise WindowsSupervisorDeploymentError(f"{label} has missing or unknown fields.")
    return value


def deployment_config_from_data(data: Any) -> WindowsSupervisorDeploymentConfig:
    top = _exact_keys(data, {"version", "config_root", "roots"}, "Deployment config")
    if top["version"] != 1 or isinstance(top["version"], bool):
        raise WindowsSupervisorDeploymentError("Unsupported supervisor deployment config version.")
    try:
        config_root = Path(top["config_root"])
        if not config_root.is_absolute():
            raise ValueError("config_root must be absolute")
        if not isinstance(top["roots"], list) or not top["roots"]:
            raise ValueError("roots must be a non-empty list")
        roots = []
        for raw in top["roots"]:
            item = _exact_keys(raw, {
                "root_id", "parent_path", "root_path", "parent_identity",
                "parent_dacl_sddl", "attestation_file_dacl_sddl",
            }, "Root trust record")
            identity = _exact_keys(item["parent_identity"], {
                "volume_serial_number", "file_index",
            }, "Parent identity")
            roots.append(WindowsSupervisorRootTrust(
                root_id=item["root_id"],
                parent_path=Path(item["parent_path"]),
                root_path=Path(item["root_path"]),
                parent_identity=WindowsDirectoryIdentity(
                    identity["volume_serial_number"], identity["file_index"],
                ),
                parent_dacl_sddl=item["parent_dacl_sddl"],
                attestation_file_dacl_sddl=item["attestation_file_dacl_sddl"],
            ))
        return WindowsSupervisorDeploymentConfig(config_root=config_root, roots=tuple(roots))
    except WindowsSupervisorDeploymentError:
        raise
    except Exception as exc:
        raise WindowsSupervisorDeploymentError("Invalid supervisor deployment configuration.") from exc


def load_trusted_deployment_config(
    path: str | Path,
    *,
    trusted_directory_identity: WindowsDirectoryIdentity,
    trusted_directory_dacl_sddl: str,
    trusted_file_dacl_sddl: str,
    adapter: Any | None = None,
) -> WindowsSupervisorDeploymentConfig:
    """Read config relative to a retained, installer-attested directory handle."""
    config_path = Path(path)
    if not config_path.is_absolute() or not config_path.name:
        raise WindowsSupervisorDeploymentError("Deployment config path must be absolute.")
    filesystem = adapter or PyWin32WindowsHandleAclAdapter()
    directory_handle = None
    file_handle = None
    try:
        directory_handle = open_directory_anchored(
            config_path.parent, filesystem, read_only=True,
        )
        if not filesystem.handle_is_directory(directory_handle) or filesystem.handle_is_reparse_point(directory_handle):
            raise WindowsSupervisorDeploymentError("Deployment config directory is not a trusted directory.")
        if filesystem.handle_identity(directory_handle) != trusted_directory_identity:
            raise WindowsSupervisorDeploymentError("Deployment config directory identity changed.")
        if not protected_dacl_sddl_matches(
            filesystem.read_handle_dacl_sddl(directory_handle), trusted_directory_dacl_sddl,
        ):
            raise WindowsSupervisorDeploymentError("Deployment config directory DACL changed.")
        file_handle = filesystem.open_file_child(
            directory_handle, config_path.name,
            desired_access=0x80000000 | 0x00020000 | 0x00100000,
        )
        if filesystem.file_handle_is_reparse_point(file_handle) or not filesystem.file_handle_is_regular(file_handle):
            raise WindowsSupervisorDeploymentError("Deployment config is not a regular non-reparse file.")
        if not protected_dacl_sddl_matches(
            filesystem.read_file_handle_dacl_sddl(file_handle), trusted_file_dacl_sddl,
        ):
            raise WindowsSupervisorDeploymentError("Deployment config file DACL changed.")
        descriptor = filesystem.file_handle_open_fd(file_handle, os.O_RDONLY)
        with os.fdopen(descriptor, "rb") as stream:
            payload = stream.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            raise WindowsSupervisorDeploymentError("Deployment config exceeds its size limit.")
        data = json.loads(payload.decode("utf-8"), object_pairs_hook=_reject_duplicate_pairs)
        deployment = deployment_config_from_data(data)
        if deployment.config_root != config_path.parent:
            raise WindowsSupervisorDeploymentError(
                "Deployment config root must match its verified containing directory."
            )
        return deployment
    except WindowsSupervisorDeploymentError:
        raise
    except Exception as exc:
        raise WindowsSupervisorDeploymentError("Could not load trusted supervisor deployment config.") from exc
    finally:
        if file_handle is not None:
            file_handle.close()
        if directory_handle is not None:
            directory_handle.close()


def current_process_user_sid() -> str:
    """Return the authenticated process token user SID (never account-name lookup)."""
    if os.name != "nt":
        raise WindowsSupervisorDeploymentError("Supervisor deployment is Windows-only.")
    from ctypes import wintypes

    TOKEN_QUERY, TOKEN_USER = 0x0008, 1
    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    advapi.OpenProcessToken.restype = wintypes.BOOL
    advapi.GetTokenInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    advapi.GetTokenInformation.restype = wintypes.BOOL
    advapi.ConvertSidToStringSidW.argtypes = [wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)]
    advapi.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    # LocalFree is forwarded differently across supported Windows builds.
    # Resolve the documented API from Kernel32 first, then KernelBase where
    # Kernel32's export table does not expose the forwarded symbol.
    try:
        local_free = kernel.LocalFree
    except AttributeError:
        kernel_base = ctypes.WinDLL("kernelbase", use_last_error=True)
        try:
            local_free = kernel_base.LocalFree
        except AttributeError as exc:
            raise WindowsSupervisorDeploymentError(
                "Windows LocalFree API is unavailable."
            ) from exc
    local_free.argtypes = [wintypes.HLOCAL]
    local_free.restype = wintypes.HLOCAL
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    token = wintypes.HANDLE()
    if not advapi.OpenProcessToken(kernel.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD()
        advapi.GetTokenInformation(token, TOKEN_USER, None, 0, ctypes.byref(needed))
        if not 0 < needed.value <= 65536:
            raise WindowsSupervisorDeploymentError("Current process token user data is invalid.")
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi.GetTokenInformation(token, TOKEN_USER, buffer, needed.value, ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        sid_pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0]
        rendered = wintypes.LPWSTR()
        if not advapi.ConvertSidToStringSidW(sid_pointer, ctypes.byref(rendered)):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return rendered.value
        finally:
            local_free(ctypes.cast(rendered, wintypes.HLOCAL))
    finally:
        kernel.CloseHandle(token)


def _redactor_factory(_profile: str, material: dict[str, str]):
    if not isinstance(material, dict) or any(
        not isinstance(key, str) or not key or not isinstance(value, str) or not value
        for key, value in material.items()
    ):
        raise WindowsSupervisorDeploymentError("Redaction material is invalid.")
    secrets = tuple(CredentialValue(value) for value in material.values())

    def create() -> SecretRedactor:
        redactor = SecretRedactor(max_buffer_chars=8_000_000, max_chunk_chars=8_000_000)
        if secrets:
            redactor.register_many(secrets)
        return redactor
    return create


def run_installed_supervisor_bootstrap(
    *,
    deployment: WindowsSupervisorDeploymentConfig,
    database_config_root: str | Path | None = None,
    database_schema: str | None = None,
    adapter_factory=None,
    api_factory=None,
    environ=None,
    process_api=None,
    pipe_api=None,
    broker_invocation_service_factory=None,
    inference_frame_handler_factory=None,
    inference_pipe_api_factory=None,
    enable_local_model_inference: bool = False,
):
    """Run detached bootstrap with trusted database, redaction, broker, and inference providers."""
    if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
        raise TypeError("deployment must be a verified WindowsSupervisorDeploymentConfig")
    if type(enable_local_model_inference) is not bool:
        raise WindowsSupervisorDeploymentError("Local-model inference opt-in must be a bool.")
    if enable_local_model_inference:
        if inference_frame_handler_factory is not None:
            raise WindowsSupervisorDeploymentError(
                "Local-model inference opt-in conflicts with an explicit inference handler factory."
            )
        from integrations.local_model_inference_gateway import (
            create_local_model_inference_handler_factory,
        )
        inference_frame_handler_factory = create_local_model_inference_handler_factory()
    from core.orchestrator.bootstrap import create_local_database_runtime

    db_root = Path(database_config_root) if database_config_root is not None else deployment.config_root
    if not db_root.is_absolute():
        raise WindowsSupervisorDeploymentError("Database config root must be absolute.")
    def database_factory():
        configured = create_local_database_runtime(config_root=db_root)
        if database_schema is None:
            return configured
        if not isinstance(database_schema, str) or not database_schema:
            raise WindowsSupervisorDeploymentError("Database schema override is invalid.")
        return DatabaseRuntime(
            settings=replace(configured.settings, schema=database_schema),
            connection_factory=configured.connection_factory,
        )

    return run_configured_supervisor_bootstrap(
        root_trust_resolver=deployment.resolve_root,
        database_factory=database_factory,
        user_sid_provider=current_process_user_sid,
        redactor_factory_resolver=_redactor_factory,
        adapter_factory=adapter_factory,
        api_factory=api_factory,
        environ=environ,
        process_api=process_api,
        pipe_api=pipe_api,
        broker_invocation_service_factory=broker_invocation_service_factory,
        inference_frame_handler_factory=inference_frame_handler_factory,
        inference_pipe_api_factory=inference_pipe_api_factory,
    )


def create_installed_supervisor_project_github_broker_factory(
    *,
    deployment: WindowsSupervisorDeploymentConfig,
    operations_by_project,
    database_config_root: str | Path | None = None,
    database_schema: str | None = None,
    requester_id: str = "frankenstein-worker",
    requester_kind: str = "system",
):
    """Build the explicit opt-in installed-worker GitHub broker callback.

    The caller supplies already trusted, project-bound operations. This
    function constructs the installed PostgreSQL task repository and binds
    project selection to its persisted task/attempt snapshot. Pass the result
    as broker_invocation_service_factory to
    run_installed_supervisor_bootstrap(); it is never enabled implicitly.
    """
    if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
        raise TypeError("deployment must be a verified WindowsSupervisorDeploymentConfig")
    from core.orchestrator.bootstrap import create_local_database_runtime
    from core.orchestrator.repositories import PostgresTaskRepository
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    db_root = (
        Path(database_config_root)
        if database_config_root is not None
        else deployment.config_root
    )
    if not db_root.is_absolute():
        raise WindowsSupervisorDeploymentError("Database config root must be absolute.")
    configured = create_local_database_runtime(config_root=db_root)
    if database_schema is not None:
        if not isinstance(database_schema, str) or not database_schema:
            raise WindowsSupervisorDeploymentError("Database schema override is invalid.")
        configured = DatabaseRuntime(
            settings=replace(configured.settings, schema=database_schema),
            connection_factory=configured.connection_factory,
        )
    repository = PostgresTaskRepository(configured)
    try:
        return create_project_bound_github_repository_metadata_invocation_service_factory(
            repository=repository,
            operations_by_project=operations_by_project,
            requester_id=requester_id,
            requester_kind=requester_kind,
        )
    except Exception:
        raise WindowsSupervisorDeploymentError(
            "Installed project GitHub broker composition is invalid."
        ) from None


def create_installed_supervisor_ack_recovery(
    *,
    deployment: WindowsSupervisorDeploymentConfig,
    database_config_root: str | Path | None = None,
    adapter_factory=None,
    api_factory=None,
    process_inspector=None,
):
    """Build the installed worker's mandatory pre-readiness ACK recovery.

    Pass the returned object's recover_pending method as
    WorkerService(startup_recovery=...). This does not start a worker,
    launch a harness, or mutate deployment trust configuration.
    """
    if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
        raise TypeError("deployment must be a verified WindowsSupervisorDeploymentConfig")
    from core.orchestrator.bootstrap import create_local_database_runtime
    from integrations.windows_supervisor_ack_recovery import (
        WindowsSupervisorPendingAckRecovery,
    )

    db_root = Path(database_config_root) if database_config_root is not None else deployment.config_root
    if not db_root.is_absolute():
        raise WindowsSupervisorDeploymentError("Database config root must be absolute.")
    database = create_local_database_runtime(config_root=db_root)
    return WindowsSupervisorPendingAckRecovery(
        database=database,
        deployment=deployment,
        adapter_factory=adapter_factory,
        api_factory=api_factory,
        process_inspector=process_inspector,
    )


def create_installed_supervisor_live_reconnect_provider(
    *,
    deployment: WindowsSupervisorDeploymentConfig,
    database_config_root: str | Path | None = None,
    adapter_factory=None,
    api_factory=None,
    process_inspector=None,
):
    """Build the authenticated no-launch provider used by detached adapters.

    Supply the returned provider to the Hermes and/or OMP registry composition
    as the matching reconnect_provider. It only reconnects to a currently
    running, identity-verified supervisor and never starts a replacement.
    """
    if not isinstance(deployment, WindowsSupervisorDeploymentConfig):
        raise TypeError("deployment must be a verified WindowsSupervisorDeploymentConfig")
    from core.orchestrator.bootstrap import create_local_database_runtime
    from integrations.windows_supervisor_ack_recovery import (
        WindowsSupervisorLiveReconnectProvider,
    )

    db_root = Path(database_config_root) if database_config_root is not None else deployment.config_root
    if not db_root.is_absolute():
        raise WindowsSupervisorDeploymentError("Database config root must be absolute.")
    database = create_local_database_runtime(config_root=db_root)
    return WindowsSupervisorLiveReconnectProvider(
        database=database,
        deployment=deployment,
        adapter_factory=adapter_factory,
        api_factory=api_factory,
        process_inspector=process_inspector,
    )
