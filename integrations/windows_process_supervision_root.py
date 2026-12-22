"""Handle-anchored provisioning for the private Windows supervision root.

The caller supplies an already-open, trusted parent directory handle and a
reviewed protected allow-list policy. This module creates exactly one new
child relative to that handle, applies and verifies its protected DACL through
the returned handle, and returns a lease retaining that same directory object.
It never creates parent directories or reopens the new root by pathname.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from integrations.windows_acl import (
    WindowsAclError,
    compile_protected_directory_dacl,
    protected_dacl_sddl_matches,
)
from integrations.windows_acl_handles import (
    WindowsDirectoryHandle,
    WindowsDirectoryIdentity,
    WindowsHandleAclAdapter,
)
from integrations.windows_service_provisioning import ProvisioningAclPolicy


# FILE_READ_ATTRIBUTES | FILE_TRAVERSE | SYNCHRONIZE | READ_CONTROL |
# WRITE_DAC | FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY.
_ROOT_ACCESS = (
    0x00000001 | 0x00000080 | 0x00000020 | 0x00100000 | 0x00020000
    | 0x00040000 | 0x00000002 | 0x00000004
)


@dataclass(frozen=True, slots=True)
class WindowsSupervisionRootAttestation:
    path: str
    identity: WindowsDirectoryIdentity
    directory_dacl_sddl: str
    file_dacl_sddl: str


class WindowsSupervisionRootLease:
    """Retains the exact newly created and DACL-verified root handle."""

    def __init__(
        self,
        adapter: WindowsHandleAclAdapter,
        handle: WindowsDirectoryHandle,
        attestation: WindowsSupervisionRootAttestation,
    ) -> None:
        self._adapter = adapter
        self._handle = handle
        self.attestation = attestation
        self._closed = False

    @property
    def directory_handle(self) -> WindowsDirectoryHandle:
        if self._closed:
            raise WindowsAclError("Supervision root lease is closed.")
        return self._handle

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._handle.close()

    def __enter__(self) -> "WindowsSupervisionRootLease":
        if self._closed:
            raise WindowsAclError("Supervision root lease is closed.")
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()


class WindowsSupervisionRootProvisioner:
    """Create and secure one new supervision-root directory under a trusted parent."""

    def __init__(self, adapter: WindowsHandleAclAdapter) -> None:
        self._adapter = adapter


    def open_existing(
        self,
        *,
        parent_handle: WindowsDirectoryHandle,
        parent_identity: WindowsDirectoryIdentity,
        root_name: str,
        root_path: Path,
        attestation: WindowsSupervisionRootAttestation,
    ) -> WindowsSupervisionRootLease:
        """Reopen a previously provisioned root relative to a trusted parent.

        The expected identity and DACLs must come from trusted installer
        configuration/state, never from values read from the candidate root.
        This method does not create, repair, or weaken an existing directory.
        """
        adapter = self._adapter
        if not isinstance(root_path, Path) or not root_path.is_absolute():
            raise WindowsAclError("Supervision root path must be absolute.")
        if root_path.name != root_name or root_path.parent == root_path:
            raise WindowsAclError("Supervision root name and path do not agree.")
        if not isinstance(attestation, WindowsSupervisionRootAttestation):
            raise TypeError("attestation must be a WindowsSupervisionRootAttestation")
        if attestation.path != str(root_path):
            raise WindowsAclError("Trusted root attestation targets another path.")
        if not attestation.directory_dacl_sddl or not attestation.file_dacl_sddl:
            raise WindowsAclError("Trusted root attestation is incomplete.")
        if not adapter.handle_is_directory(parent_handle):
            raise WindowsAclError("Supervision root parent handle is not a directory.")
        if adapter.handle_is_reparse_point(parent_handle):
            raise WindowsAclError("Supervision root parent cannot be a reparse point.")
        if adapter.handle_identity(parent_handle) != parent_identity:
            raise WindowsAclError("Supervision root parent identity changed before open.")

        opened: WindowsDirectoryHandle | None = None
        try:
            opened = adapter.open_directory_child(
                parent_handle, root_name, final=True,
            )
            if not adapter.handle_is_directory(opened):
                raise WindowsAclError("Existing supervision root is not a directory.")
            if adapter.handle_is_reparse_point(opened):
                raise WindowsAclError("Existing supervision root is a reparse point.")
            if adapter.handle_identity(opened) != attestation.identity:
                raise WindowsAclError("Existing supervision root identity differs from trusted attestation.")
            actual_dacl = adapter.read_handle_dacl_sddl(opened)
            if not protected_dacl_sddl_matches(
                actual_dacl, attestation.directory_dacl_sddl,
            ):
                raise WindowsAclError("Existing supervision root DACL differs from trusted attestation.")
            if adapter.handle_identity(parent_handle) != parent_identity:
                raise WindowsAclError("Supervision root parent identity changed during open.")
            lease = WindowsSupervisionRootLease(adapter, opened, attestation)
            opened = None
            return lease
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Existing supervision root could not be reopened and verified."
            ) from exc
        finally:
            if opened is not None:
                opened.close()

    def create(
        self,
        *,
        parent_handle: WindowsDirectoryHandle,
        parent_identity: WindowsDirectoryIdentity,
        root_name: str,
        root_path: Path,
        policy: ProvisioningAclPolicy,
    ) -> WindowsSupervisionRootLease:
        adapter = self._adapter
        if not isinstance(root_path, Path) or not root_path.is_absolute():
            raise WindowsAclError("Supervision root path must be absolute.")
        if policy.path != root_path:
            raise WindowsAclError("Supervision root policy must target the exact requested path.")
        if root_path.name != root_name or root_path.parent == root_path:
            raise WindowsAclError("Supervision root name and path do not agree.")
        if not adapter.handle_is_directory(parent_handle):
            raise WindowsAclError("Supervision root parent handle is not a directory.")
        if adapter.handle_is_reparse_point(parent_handle):
            raise WindowsAclError("Supervision root parent cannot be a reparse point.")
        if adapter.handle_identity(parent_handle) != parent_identity:
            raise WindowsAclError("Supervision root parent identity changed before creation.")

        # Compile and validate all policy principals before making a filesystem change.
        compiled = compile_protected_directory_dacl(policy, adapter)
        if compiled.path != root_path:
            raise WindowsAclError("Compiled supervision-root policy targets another path.")

        created: WindowsDirectoryHandle | None = None
        try:
            created = adapter.create_directory_child(
                parent_handle, root_name, desired_access=_ROOT_ACCESS
            )
            if not adapter.handle_is_directory(created):
                raise WindowsAclError("Created supervision root is not a directory.")
            if adapter.handle_is_reparse_point(created):
                raise WindowsAclError("Created supervision root is a reparse point.")
            before = adapter.handle_identity(created)
            adapter.write_handle_dacl_sddl(created, compiled.sddl)
            actual = adapter.read_handle_dacl_sddl(created)
            after = adapter.handle_identity(created)
            if before != after:
                raise WindowsAclError("Supervision root identity changed during DACL application.")
            if not protected_dacl_sddl_matches(actual, compiled.sddl):
                raise WindowsAclError(
                    "Supervision root DACL read-back differs from the compiled allow-list "
                    f"(expected {compiled.sddl!r}; actual {actual!r})."
                )
            if adapter.handle_identity(parent_handle) != parent_identity:
                raise WindowsAclError("Supervision root parent identity changed during creation.")
            attestation = WindowsSupervisionRootAttestation(
                path=str(root_path),
                identity=after,
                directory_dacl_sddl=compiled.sddl,
                file_dacl_sddl=compiled.sddl.replace(";OICI;", ";;"),
            )
            lease = WindowsSupervisionRootLease(adapter, created, attestation)
            created = None
            return lease
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Supervision root creation or protection failed; the root is not trusted."
            ) from exc
        finally:
            if created is not None:
                created.close()
