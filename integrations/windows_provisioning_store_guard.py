"""Handle-bound security gate for the Windows provisioning journal store.

This guard validates a directory through the trusted-parent handle walk and
compares its handle-read DACL with the exact reviewed protected allow-list.
It retains verified lock and journal file handles for handle-bound I/O; callers
must not treat this lease as authorization for privileged recovery.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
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
    """Own verified directory and child-file handles for handle-bound store I/O.

    This process-local lease is not authorization for privileged recovery.
    Child handles are opened relative to directory_handle and remain owned by
    the lease; descriptors are short-lived duplicates of those same file objects.
    """

    def __init__(
        self, adapter, handle, attestation: WindowsProvisioningStoreAttestation,
        policy: ProvisioningAclPolicy, expected_file_dacl_sddl: str,
    ) -> None:
        self._adapter = adapter
        self._handle = handle
        self.attestation = attestation
        self._policy = policy
        self._expected_file_dacl_sddl = expected_file_dacl_sddl
        self._file_handles = {}
        self._closed = False

    @property
    def directory_handle(self):
        if self._closed:
            raise WindowsAclError("Provisioning store lease is closed.")
        return self._handle

    @property
    def file_handles(self) -> tuple[str, ...]:
        if self._closed:
            raise WindowsAclError("Provisioning store lease is closed.")
        return tuple(self._file_handles)

    def open_file(self, name: str):
        """Open and verify one existing store file with role-specific access."""
        if self._closed:
            raise WindowsAclError("Provisioning store lease is closed.")
        if name not in {"provisioning.lock", "provisioning.jsonl"}:
            raise WindowsAclError("Only reviewed provisioning store files may be opened.")
        if name in self._file_handles:
            raise WindowsAclError("Provisioning store file is already open.")
        adapter = self._adapter
        handle = None
        try:
            # Lock needs read/write data for the byte-range lock. The journal
            # needs read-data plus append-data, never arbitrary overwrite access.
            if name == "provisioning.lock":
                access = 0x00020000 | 0x00000080 | 0x00100000 | 0x00000001 | 0x00000002
            else:
                access = 0x00020000 | 0x00000080 | 0x00100000 | 0x00000001 | 0x00000004
            handle = adapter.open_file_child(self.directory_handle, name, desired_access=access)
            if not adapter.file_handle_is_regular(handle):
                raise WindowsAclError("Provisioning store child is not a regular file.")
            if adapter.file_handle_is_reparse_point(handle):
                raise WindowsAclError("Provisioning store child cannot be a reparse point.")
            before = adapter.file_handle_identity(handle)
            actual = adapter.read_file_handle_dacl_sddl(handle)
            after = adapter.file_handle_identity(handle)
            if before != after:
                raise WindowsAclError("Provisioning store file identity changed during verification.")
            if actual != self._expected_file_dacl_sddl:
                raise WindowsAclError("Provisioning store file DACL does not match the reviewed protected policy.")
            self._file_handles[name] = handle
            handle = None
            return self._file_handles[name]
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError("Provisioning store file could not be safely opened and verified.") from exc
        finally:
            if handle is not None:
                handle.close()

    def open_file_descriptor(self, name: str, flags: int) -> int:
        """Duplicate a verified file handle into a short-lived CRT descriptor."""
        if self._closed or name not in self._file_handles:
            raise WindowsAclError("Provisioning store file is not open in this lease.")
        allowed = (
            {os.O_RDWR}
            if name == "provisioning.lock"
            else {os.O_RDONLY, os.O_WRONLY | os.O_APPEND}
        )
        if flags not in allowed:
            raise WindowsAclError("Descriptor access is not allowed for this provisioning file.")
        try:
            return self._adapter.file_handle_open_fd(self._file_handles[name], flags)
        except Exception as exc:
            raise WindowsAclError("Provisioning store file descriptor could not be created.") from exc

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for handle in reversed(tuple(self._file_handles.values())):
            handle.close()
        self._file_handles.clear()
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
        # File ACEs use the same principals and rights without inheritance flags.
        expected_file = expected.replace(";OICI;", ";;")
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
            lease = WindowsProvisioningStoreLease(
                self._adapter, handle, attestation, policy, expected_file
            )
            handle = None
            return lease
        finally:
            if handle is not None:
                handle.close()
