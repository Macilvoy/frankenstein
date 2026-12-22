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


class WindowsProvisioningStoreLease:
    """Own a verified directory handle for subsequent parent-relative operations.

    This process-local lease is not authorization for privileged recovery.
    Callers must use directory_handle as the root for relative file operations;
    reopening lease.path discards the protection this lease provides.
    """

    def __init__(self, adapter, handle, attestation: WindowsProvisioningStoreAttestation) -> None:
        self._handle = handle
        self.attestation = attestation
        self._closed = False

    @property
    def directory_handle(self):
        if self._closed:
            raise WindowsAclError("Provisioning store lease is closed.")
        return self._handle

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._handle.close()

    def __enter__(self):
        if self._closed:
            raise WindowsAclError("Provisioning store lease is closed.")
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


class WindowsProvisioningStoreGuard:
    """Verify the journal directory's identity, ancestry, and exact protected DACL."""

    def __init__(self, adapter: WindowsHandleAclAdapter) -> None:
        self._adapter = adapter

    def verify(self, policy: ProvisioningAclPolicy) -> WindowsProvisioningStoreAttestation:
        """Verify the store and close its handle; retained access uses open_verified."""
        with self.open_verified(policy) as lease:
            return lease.attestation

    def open_verified(self, policy: ProvisioningAclPolicy) -> WindowsProvisioningStoreLease:
        """Return a lease retaining the exact handle whose DACL was verified.

        The caller must perform subsequent child opens relative to
        lease.directory_handle, never by reopening the attestation path.
        """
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
            attestation = WindowsProvisioningStoreAttestation(
                path=str(policy.path), identity=before, expected_dacl_sddl=expected
            )
            lease = WindowsProvisioningStoreLease(self._adapter, handle, attestation)
            handle = None
            return lease
        finally:
            if handle is not None:
                handle.close()
