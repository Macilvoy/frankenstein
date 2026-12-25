"""One-shot per-user bootstrap for a trusted Windows supervisor deployment.

This is an explicit installer operation. It creates a dedicated protected
configuration directory below the current user's Frankenstein data directory,
then provisions and attests one execution root. It never repairs or adopts
pre-existing paths and fails closed on any partial or conflicting installation.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from integrations.windows_acl import (
    WindowsAclError,
    compile_protected_directory_dacl,
    protected_dacl_sddl_matches,
)
from integrations.windows_acl_handles import (
    WindowsDirectoryIdentity,
    WindowsHandleAclAdapter,
    open_directory_anchored,
)
from integrations.windows_process_supervision_root import (
    WindowsSupervisionRootAttestationStore,
    WindowsSupervisionRootProvisioner,
)
from integrations.windows_service_provisioning import ProvisioningAclPolicy
from integrations.windows_supervisor_deployment import (
    WindowsSupervisorDeploymentConfig,
    WindowsSupervisorRootTrust,
)


@dataclass(frozen=True, slots=True)
class WindowsSupervisorProvisioningResult:
    deployment_config: Path
    root_id: str
    root_path: Path
    trusted_directory_identity: WindowsDirectoryIdentity
    trusted_directory_dacl_sddl: str
    trusted_file_dacl_sddl: str

    def to_cli_arguments(self) -> tuple[str, ...]:
        return (
            "--supervisor-deployment-config", str(self.deployment_config),
            "--supervisor-root-id", self.root_id,
            "--supervisor-trusted-directory-volume-serial",
            str(self.trusted_directory_identity.volume_serial),
            "--supervisor-trusted-directory-file-index",
            str(self.trusted_directory_identity.file_index),
            "--supervisor-trusted-directory-dacl-sddl",
            self.trusted_directory_dacl_sddl,
            "--supervisor-trusted-file-dacl-sddl",
            self.trusted_file_dacl_sddl,
        )


def provision_current_user_supervisor_deployment(
    *,
    root_id: str,
    local_data_root: str | Path | None = None,
    adapter: WindowsHandleAclAdapter | None = None,
    win32crypt: Any | None = None,
) -> WindowsSupervisorProvisioningResult:
    """Create a fresh per-user deployment and return its verified trust anchors.

    The operation is Windows-only and create-once. The existing
    %LOCALAPPDATA%\\Frankenstein directory is used only as the anchored parent
    for creating a new dedicated child; its ACL is not adopted as a trust
    policy. The new child receives a protected allow-list DACL and is verified
    by handle before any root or deployment artifact is written.
    """
    if os.name != "nt":
        raise OSError("Windows supervisor provisioning is available only on Windows.")
    if not isinstance(root_id, str) or not root_id.strip() or len(root_id) > 128:
        raise ValueError("root_id must be a non-empty identifier of at most 128 characters.")
    if any(ch in root_id for ch in "\\\\/:" ) or root_id in {".", ".."}:
        raise ValueError("root_id contains an unsafe path character.")

    if adapter is None:
        from integrations.windows_acl_pywin32_handles import PyWin32WindowsHandleAclAdapter
        adapter = PyWin32WindowsHandleAclAdapter(allow_mutation=True)

    base = Path(local_data_root) if local_data_root is not None else (
        Path(os.environ["LOCALAPPDATA"]) / "Frankenstein"
    )
    if not base.is_absolute():
        raise ValueError("The per-user Frankenstein data root must be absolute.")
    config_root = base / "supervisor"
    root_name = "executions"
    root_path = config_root / root_name
    deployment_path = config_root / "deployment.json"

    base_handle = open_directory_anchored(base, adapter)
    config_handle = None
    root_lease = None
    try:
        if not adapter.handle_is_directory(base_handle) or adapter.handle_is_reparse_point(base_handle):
            raise WindowsAclError("Per-user Frankenstein data root is not a safe directory.")
        domain = os.environ.get("USERDOMAIN", "").strip()
        username = os.environ.get("USERNAME", "").strip()
        user_account = (domain + chr(92) + username) if domain else username
        if not user_account:
            raise WindowsAclError("Could not resolve the current interactive Windows account.")
        policy = ProvisioningAclPolicy(
            path=config_root,
            principals=("SYSTEM", "BUILTIN\\Administrators", user_account),
            service_rights="full-control",
        )
        compiled = compile_protected_directory_dacl(policy, adapter)
        config_handle = adapter.create_directory_child(
            base_handle, config_root.name,
            desired_access=0x00000001 | 0x00000080 | 0x00000020
            | 0x00100000 | 0x00020000 | 0x00020000 | 0x00040000
            | 0x00000002 | 0x00000004,
        )
        if not adapter.handle_is_directory(config_handle) or adapter.handle_is_reparse_point(config_handle):
            raise WindowsAclError("New supervisor configuration path is not a regular directory.")
        config_identity = adapter.handle_identity(config_handle)
        adapter.write_handle_dacl_sddl(config_handle, compiled.sddl)
        actual_dacl = adapter.read_handle_dacl_sddl(config_handle)
        if adapter.handle_identity(config_handle) != config_identity:
            raise WindowsAclError("Supervisor configuration directory identity changed.")
        if not protected_dacl_sddl_matches(actual_dacl, compiled.sddl):
            raise WindowsAclError("Supervisor configuration directory DACL read-back failed.")
        file_dacl = compiled.sddl.replace(";OICI;", ";;")
        if not file_dacl or file_dacl == compiled.sddl:
            raise WindowsAclError("Could not derive the protected deployment-file DACL.")

        root_policy = ProvisioningAclPolicy(
            path=root_path,
            principals=("SYSTEM", "BUILTIN\\Administrators", user_account),
            service_rights="full-control",
        )
        root_lease = WindowsSupervisionRootProvisioner(adapter).create(
            parent_handle=config_handle,
            parent_identity=config_identity,
            root_name=root_name,
            root_path=root_path,
            policy=root_policy,
        )
        attestation_store = WindowsSupervisionRootAttestationStore(
            adapter,
            config_handle,
            expected_parent_identity=config_identity,
            expected_parent_dacl_sddl=compiled.sddl,
            expected_file_dacl_sddl=file_dacl,
            win32crypt=win32crypt,
        )
        attestation_name = attestation_store.store(root_name, root_path, root_lease.attestation)
        if not attestation_name:
            raise WindowsAclError("Supervisor root attestation was not persisted.")

        deployment = WindowsSupervisorDeploymentConfig(
            config_root=config_root,
            roots=(WindowsSupervisorRootTrust(
                root_id=root_id,
                parent_path=config_root,
                root_path=root_path,
                parent_identity=config_identity,
                parent_dacl_sddl=compiled.sddl,
                attestation_file_dacl_sddl=file_dacl,
            ),),
        )
        payload = json.dumps({
            "version": 1,
            "config_root": str(config_root),
            "roots": [{
                "root_id": root_id,
                "parent_path": str(config_root),
                "root_path": str(root_path),
                "parent_identity": {
                    "volume_serial_number": config_identity.volume_serial,
                    "file_index": config_identity.file_index,
                },
                "parent_dacl_sddl": compiled.sddl,
                "attestation_file_dacl_sddl": file_dacl,
            }],
        }, sort_keys=True, separators=(",", ":")).encode("utf-8")
        file_handle = adapter.create_file_child(
            config_handle, deployment_path.name,
            desired_access=0x80000000 | 0x40000000 | 0x00020000
            | 0x00000080 | 0x00100000 | 0x00040000,
        )
        try:
            if adapter.file_handle_is_reparse_point(file_handle) or not adapter.file_handle_is_regular(file_handle):
                raise WindowsAclError("Deployment configuration is not a regular non-reparse file.")
            adapter.write_handle_dacl_sddl(file_handle, file_dacl)
            if not protected_dacl_sddl_matches(
                adapter.read_file_handle_dacl_sddl(file_handle), file_dacl,
            ):
                raise WindowsAclError("Deployment configuration file DACL read-back failed.")
            fd = adapter.file_handle_open_fd(file_handle, os.O_WRONLY)
            try:
                view = memoryview(payload)
                while view:
                    written = os.write(fd, view)
                    if written <= 0:
                        raise OSError("Deployment configuration write made no progress.")
                    view = view[written:]
                os.fsync(fd)
            finally:
                os.close(fd)
        finally:
            file_handle.close()

        # Re-open the deployment through the same trust anchors the worker uses.
        from integrations.windows_supervisor_deployment import load_trusted_deployment_config
        verified = load_trusted_deployment_config(
            deployment_path,
            trusted_directory_identity=config_identity,
            trusted_directory_dacl_sddl=compiled.sddl,
            trusted_file_dacl_sddl=file_dacl,
            adapter=adapter,
        )
        if verified != deployment:
            raise WindowsAclError("Deployment configuration read-back differs from the provisioned trust record.")
        return WindowsSupervisorProvisioningResult(
            deployment_config=deployment_path,
            root_id=root_id,
            root_path=root_path,
            trusted_directory_identity=config_identity,
            trusted_directory_dacl_sddl=compiled.sddl,
            trusted_file_dacl_sddl=file_dacl,
        )
    except BaseException:
        # Never remove or repair partially-created security artifacts here.
        # A failed create-once bootstrap requires explicit operator inspection.
        raise
    finally:
        if root_lease is not None:
            root_lease.close()
        if config_handle is not None:
            config_handle.close()
        base_handle.close()
