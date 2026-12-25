"""Handle-anchored Windows directory ACL operations and transaction receipts.

The handle adapter is deliberately narrow. A production transaction manager must
own the receipt authority and protect its journal/state; this module never treats
a caller-provided boolean or pathname as proof of directory ownership.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from integrations.windows_acl import (
    WindowsAclError,
    WindowsAclRollbackError,
    WindowsAclVerificationError,
    compile_protected_directory_dacl,
    protected_dacl_sddl_matches,
    WindowsAclAdapter,
)
from integrations.windows_service_provisioning import ProvisioningAclPolicy


@dataclass(frozen=True, slots=True)
class WindowsDirectoryIdentity:
    volume_serial: int
    file_index: int


@dataclass(frozen=True, slots=True)
class DirectoryCreationReceipt:
    transaction_id: str
    canonical_path: str
    identity: WindowsDirectoryIdentity


class WindowsDirectoryHandle(Protocol):
    """Opaque open directory handle. Implementations must not expose a path reopen."""

    def close(self) -> None: ...


class WindowsHandleAclAdapter(WindowsAclAdapter, Protocol):
    def open_directory(self, path: Path) -> WindowsDirectoryHandle: ...
    def open_directory_root(self, root: str) -> WindowsDirectoryHandle: ...
    def open_directory_child(
        self, parent: WindowsDirectoryHandle, name: str, *, final: bool
    ) -> WindowsDirectoryHandle: ...
    def open_directory_child_readonly(
        self, parent: WindowsDirectoryHandle, name: str
    ) -> WindowsDirectoryHandle: ...
    def handle_identity(self, handle: WindowsDirectoryHandle) -> WindowsDirectoryIdentity: ...
    def handle_is_directory(self, handle: WindowsDirectoryHandle) -> bool: ...
    def handle_is_reparse_point(self, handle: WindowsDirectoryHandle) -> bool: ...
    def read_handle_dacl_sddl(self, handle: WindowsDirectoryHandle) -> str: ...
    def write_handle_dacl_sddl(self, handle: WindowsDirectoryHandle, sddl: str) -> None: ...
    def open_file_child(
        self, parent: WindowsDirectoryHandle, name: str, *, desired_access: int
    ) -> WindowsDirectoryHandle: ...
    def create_directory_child(
        self, parent: WindowsDirectoryHandle, name: str, *, desired_access: int
    ) -> WindowsDirectoryHandle: ...
    def enumerate_child_names(self, directory: WindowsDirectoryHandle) -> tuple[str, ...]: ...
    def create_file_child(
        self, parent: WindowsDirectoryHandle, name: str, *, desired_access: int
    ) -> WindowsDirectoryHandle: ...
    def file_handle_identity(self, handle: WindowsDirectoryHandle) -> WindowsDirectoryIdentity: ...
    def file_handle_is_regular(self, handle: WindowsDirectoryHandle) -> bool: ...
    def file_handle_is_reparse_point(self, handle: WindowsDirectoryHandle) -> bool: ...
    def read_file_handle_dacl_sddl(self, handle: WindowsDirectoryHandle) -> str: ...
    def file_handle_open_fd(self, handle: WindowsDirectoryHandle, flags: int) -> int: ...


def open_directory_anchored(
    path: Path, adapter: WindowsHandleAclAdapter, *, read_only: bool = False
) -> WindowsDirectoryHandle:
    """Walk an absolute path one component at a time from an open filesystem root.

    Each child is opened relative to its already-validated parent handle. The
    parent remains open until the child has been opened and validated. No
    full-path reopen or path-based fallback is permitted by this contract.
    """
    if not isinstance(path, Path) or not path.is_absolute():
        raise WindowsAclError("Trusted-parent traversal requires an absolute path.")
    parts = path.parts
    if not parts or not path.anchor or any(part in ("", ".", "..") for part in parts[1:]):
        raise WindowsAclError("Directory path contains an unsafe component.")
    current: WindowsDirectoryHandle | None = None
    try:
        current = adapter.open_directory_root(path.anchor)
        if not adapter.handle_is_directory(current):
            raise WindowsAclError("Filesystem root handle is not a directory.")
        if adapter.handle_is_reparse_point(current):
            raise WindowsAclError("Filesystem root handle cannot be a reparse point.")
        components = parts[1:]
        if read_only and not components:
            raise WindowsAclError("Read-only observation requires a directory below the volume root.")
        for index, component in enumerate(components):
            if read_only and index == len(components) - 1:
                child = adapter.open_directory_child_readonly(current, component)
            else:
                child = adapter.open_directory_child(
                    current, component, final=index == len(components) - 1
                )
            try:
                if not adapter.handle_is_directory(child):
                    raise WindowsAclError("A traversed path component is not a directory.")
                if adapter.handle_is_reparse_point(child):
                    raise WindowsAclError("A traversed path component is a reparse point.")
            except Exception:
                child.close()
                raise
            parent = current
            try:
                parent.close()
            except Exception:
                child.close()
                raise
            current = child
        result = current
        current = None
        return result
    except WindowsAclError:
        raise
    except Exception as exc:
        raise WindowsAclError(
            "Trusted-parent directory traversal failed closed."
        ) from exc
    finally:
        if current is not None:
            current.close()


class ProvisioningTransactionAuthority:
    """In-process authority for directories created by one active transaction.

    The installer/transaction coordinator is the only intended owner. It calls
    record_created_directory immediately after creating a directory and while it
    still holds the directory handle. A durable, ACL-protected journal is still
    required before crash recovery or live machine provisioning is enabled.
    """

    def __init__(self, transaction_id: str) -> None:
        if not isinstance(transaction_id, str) or not transaction_id.strip():
            raise ValueError("A non-empty transaction ID is required.")
        self._transaction_id = transaction_id
        self._receipts: dict[str, DirectoryCreationReceipt] = {}
        self._active = True

    def record_created_directory(
        self,
        path: Path,
        handle: WindowsDirectoryHandle,
        adapter: WindowsHandleAclAdapter,
    ) -> DirectoryCreationReceipt:
        if not self._active:
            raise WindowsAclError("Provisioning transaction is no longer active.")
        if not adapter.handle_is_directory(handle) or adapter.handle_is_reparse_point(handle):
            raise WindowsAclError("Only a newly created, non-reparse directory can be recorded.")
        canonical = str(path.resolve(strict=True)).casefold()
        receipt = DirectoryCreationReceipt(
            self._transaction_id, canonical, adapter.handle_identity(handle)
        )
        if canonical in self._receipts:
            raise WindowsAclError("Directory is already recorded by this transaction.")
        self._receipts[canonical] = receipt
        return receipt

    def validate(
        self,
        receipt: DirectoryCreationReceipt,
        path: Path,
        identity: WindowsDirectoryIdentity,
    ) -> bool:
        if not self._active or not isinstance(receipt, DirectoryCreationReceipt):
            return False
        canonical = str(path.resolve(strict=True)).casefold()
        return (
            receipt.transaction_id == self._transaction_id
            and receipt.canonical_path == canonical
            and receipt.identity == identity
            and self._receipts.get(canonical) is receipt
        )

    def complete(self) -> None:
        self._active = False
        self._receipts.clear()


class WindowsHandleDirectoryAclBackend:
    """Apply/read-back/restore a DACL using one open handle for the full operation."""

    def __init__(self, adapter: WindowsHandleAclAdapter) -> None:
        self._adapter = adapter

    def apply(
        self,
        policy: ProvisioningAclPolicy,
        *,
        receipt: DirectoryCreationReceipt,
        transaction: ProvisioningTransactionAuthority,
    ) -> str:
        adapter = self._adapter
        handle = open_directory_anchored(policy.path, adapter)
        try:
            if not adapter.handle_is_directory(handle):
                raise WindowsAclError("ACL target handle is not a directory.")
            if adapter.handle_is_reparse_point(handle):
                raise WindowsAclError("ACL target handle identifies a reparse point.")
            identity = adapter.handle_identity(handle)
            if not transaction.validate(receipt, policy.path, identity):
                raise WindowsAclError("ACL target is not owned by the active provisioning transaction.")
            compiled = compile_protected_directory_dacl(policy, adapter)
            previous = adapter.read_handle_dacl_sddl(handle)
            try:
                adapter.write_handle_dacl_sddl(handle, compiled.sddl)
                actual = adapter.read_handle_dacl_sddl(handle)
                if not protected_dacl_sddl_matches(actual, compiled.sddl):
                    raise WindowsAclVerificationError(
                        "Windows did not retain the exact requested protected DACL."
                    )
            except Exception as original:
                try:
                    adapter.write_handle_dacl_sddl(handle, previous)
                    if not protected_dacl_sddl_matches(adapter.read_handle_dacl_sddl(handle), previous):
                        raise WindowsAclRollbackError("Previous DACL restoration did not verify.")
                except Exception as rollback_error:
                    raise WindowsAclRollbackError(
                        "ACL application failed and handle-based restoration is unverified."
                    ) from rollback_error
                if isinstance(original, WindowsAclError):
                    raise
                raise WindowsAclError(
                    "ACL application failed; previous DACL was restored and verified."
                ) from original
            return compiled.sddl
        finally:
            handle.close()
