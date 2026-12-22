"""Fail-closed, adapter-backed Windows directory DACL application.

This module does not create directories or discover transaction ownership. A caller
must prove that the directory was created by the active provisioning transaction.
The injected adapter is the only OS boundary and must implement the documented
read/write semantics; production pywin32 wiring remains a separate gate.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from integrations.windows_service_provisioning import ProvisioningAclPolicy

_SID_RE = re.compile(r"^S-1-(?:[0-9]+-){1,14}[0-9]+$")
_RIGHTS = {"full-control": "FA", "read-execute": "GRGX"}


class WindowsAclError(RuntimeError):
    """Base error for fail-closed ACL operations."""


class WindowsAclVerificationError(WindowsAclError):
    """The post-write DACL did not match the requested protected DACL."""


class WindowsAclRollbackError(WindowsAclError):
    """The previous DACL could not be restored and verified."""


class WindowsAclAdapter(Protocol):
    """Narrow OS adapter; paths and SDDL are passed without shell execution."""

    def resolve_sid(self, principal: str) -> str: ...
    def is_directory(self, path: Path) -> bool: ...
    def is_reparse_point(self, path: Path) -> bool: ...
    def read_dacl_sddl(self, path: Path) -> str: ...
    def write_dacl_sddl(self, path: Path, sddl: str) -> None: ...


@dataclass(frozen=True, slots=True)
class CompiledWindowsDacl:
    path: Path
    sddl: str


def compile_protected_directory_dacl(
    policy: ProvisioningAclPolicy, adapter: WindowsAclAdapter
) -> CompiledWindowsDacl:
    """Compile the deliberately small provisioning policy into protected SDDL."""
    if policy.inheritance != "protected" or policy.deny_unlisted_principals is not True:
        raise ValueError("Only protected allow-list ACL policies are supported.")
    try:
        rights = _RIGHTS[policy.service_rights]
    except KeyError as exc:
        raise ValueError("Unsupported service ACL rights.") from exc
    if not policy.path.is_absolute():
        raise ValueError("ACL target path must be absolute.")
    if not policy.principals or len(set(policy.principals)) != len(policy.principals):
        raise ValueError("ACL principals must be non-empty and unique.")

    sids: list[str] = []
    for principal in policy.principals:
        sid = adapter.resolve_sid(principal)
        if not isinstance(sid, str) or not _SID_RE.fullmatch(sid):
            raise WindowsAclError("Principal resolution did not return a valid SID.")
        if sid in sids:
            raise ValueError("ACL principals resolve to duplicate SIDs.")
        sids.append(sid)

    # OI+CI propagate the directory's access to child files and directories.
    # D:P protects this DACL from inheriting unreviewed parent ACEs.
    aces = "".join(f"(A;OICI;{rights};;;{sid})" for sid in sids)
    return CompiledWindowsDacl(policy.path, "D:P" + aces)


class WindowsDirectoryAclBackend:
    """Apply and read back one DACL, restoring the previous DACL on failure.

    This deliberately refuses paths not explicitly created by the caller's
    current transaction. It never creates paths, follows reparse points, or
    recursively changes descendants.
    """

    def __init__(self, adapter: WindowsAclAdapter):
        self._adapter = adapter

    def apply(
        self, policy: ProvisioningAclPolicy, *, created_by_transaction: bool
    ) -> CompiledWindowsDacl:
        if created_by_transaction is not True:
            raise WindowsAclError(
                "ACL changes are restricted to directories created by this transaction."
            )
        compiled = compile_protected_directory_dacl(policy, self._adapter)
        path = compiled.path
        if not self._adapter.is_directory(path):
            raise WindowsAclError("ACL target must be an existing directory.")
        if self._adapter.is_reparse_point(path):
            raise WindowsAclError("ACL target cannot be a reparse point.")

        previous = self._adapter.read_dacl_sddl(path)
        try:
            self._adapter.write_dacl_sddl(path, compiled.sddl)
            actual = self._adapter.read_dacl_sddl(path)
            if actual != compiled.sddl:
                raise WindowsAclVerificationError(
                    "Windows did not retain the exact requested protected DACL."
                )
        except Exception as original:
            try:
                self._adapter.write_dacl_sddl(path, previous)
                restored = self._adapter.read_dacl_sddl(path)
                if restored != previous:
                    raise WindowsAclRollbackError(
                        "Previous DACL read-back did not match after restoration."
                    )
            except Exception as rollback_error:
                raise WindowsAclRollbackError(
                    "ACL application failed and previous DACL restoration is unverified."
                ) from rollback_error
            if isinstance(original, WindowsAclError):
                raise
            raise WindowsAclError(
                "ACL application failed; previous DACL was restored and verified."
            ) from original
        return compiled
