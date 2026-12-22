"""Read-only security preflight for the Windows provisioning journal directory.

This guard validates a directory through the trusted-parent handle walk and
compares its handle-read DACL with the exact reviewed protected allow-list.
It does not open journal files or make path-based journal I/O safe; callers
must not treat this preflight as authorization for privileged recovery.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from integrations.windows_acl import (
    WindowsAclError,
    compile_protected_directory_dacl,
)
from integrations.windows_acl_handles import (
    WindowsDirectoryIdentity,
    WindowsHandleAclAdapter,
    open_directory_anchored,
)
from integrations.windows_service_provisioning import ProvisioningAclPolicy


@dataclass(frozen=True, slots=True)
class WindowsProvisioningStoreAttestation:
    """Evidence observed from one open directory handle; not a durable capability."""

    path: str
    identity: WindowsDirectoryIdentity
    expected_dacl_sddl: str


class WindowsProvisioningStoreGuard:
    """Verify the journal directory's identity, ancestry, and exact protected DACL."""

    def __init__(self, adapter: WindowsHandleAclAdapter) -> None:
        self._adapter = adapter

    def verify(self, policy: ProvisioningAclPolicy) -> WindowsProvisioningStoreAttestation:
        if not isinstance(policy, ProvisioningAclPolicy):
            raise WindowsAclError("A reviewed provisioning ACL policy is required.")
        if not policy.path.is_absolute():
            raise WindowsAclError("Journal store path must be absolute.")
        if policy.service_rights != "full-control":
            raise WindowsAclError("Journal store requires the private-data full-control policy.")
        if policy.inheritance != "protected" or policy.deny_unlisted_principals is not True:
            raise WindowsAclError("Journal store requires a protected allow-list DACL.")
        expected = compile_protected_directory_dacl(policy, self._adapter).sddl
        handle = open_directory_anchored(policy.path, self._adapter)
        try:
            if not self._adapter.handle_is_directory(handle):
                raise WindowsAclError("Journal store handle is not a directory.")
            if self._adapter.handle_is_reparse_point(handle):
                raise WindowsAclError("Journal store cannot be a reparse point.")
            before = self._adapter.handle_identity(handle)
            actual = self._adapter.read_handle_dacl_sddl(handle)
            after = self._adapter.handle_identity(handle)
            if before != after:
                raise WindowsAclError("Journal store identity changed during verification.")
            if actual != expected:
                raise WindowsAclError("Journal store DACL does not match the reviewed protected policy.")
            return WindowsProvisioningStoreAttestation(
                path=str(policy.path), identity=before, expected_dacl_sddl=expected
            )
        finally:
            handle.close()
