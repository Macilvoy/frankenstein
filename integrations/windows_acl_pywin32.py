"""Concrete pywin32 adapter for Windows file DACL inspection and mutation.

Mutation is disabled by default. The current path-based SetFileSecurity API has a
path re-resolution window; do not enable writes for production provisioning until
the transaction layer uses a handle-anchored implementation and durable rollback.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from integrations.windows_acl import WindowsAclError


class PyWin32WindowsAclAdapter:
    """Resolve account SIDs and read/write protected DACLs through pywin32.

    pywin32 is imported lazily so shared orchestration and non-Windows tests do
    not acquire a Windows-only import dependency. Mutation is an explicit
    development/test gate and defaults to false.
    """

    def __init__(
        self,
        *,
        allow_mutation: bool = False,
        win32security: Any | None = None,
        win32file: Any | None = None,
    ) -> None:
        if win32security is None or win32file is None:
            if os.name != "nt":
                raise OSError("The pywin32 ACL adapter is available only on Windows.")
            try:
                import win32file as _win32file
                import win32security as _win32security
            except ImportError as exc:
                raise RuntimeError(
                    "Install the optional windows-service dependencies for Windows ACL support."
                ) from exc
            win32security = win32security or _win32security
            win32file = win32file or _win32file
        self._security = win32security
        self._file = win32file
        self._allow_mutation = allow_mutation

    def resolve_sid(self, principal: str) -> str:
        try:
            sid, _domain, _account_type = self._security.LookupAccountName(None, principal)
            return self._security.ConvertSidToStringSid(sid)
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not resolve an approved ACL principal to a SID."
            ) from exc

    def _attributes(self, path: Path) -> int:
        try:
            return self._file.GetFileAttributes(str(path))
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not inspect the ACL target attributes."
            ) from exc

    def is_directory(self, path: Path) -> bool:
        return bool(self._attributes(path) & self._file.FILE_ATTRIBUTE_DIRECTORY)

    def is_reparse_point(self, path: Path) -> bool:
        return bool(self._attributes(path) & self._file.FILE_ATTRIBUTE_REPARSE_POINT)

    def read_dacl_sddl(self, path: Path) -> str:
        security = self._security
        try:
            descriptor = security.GetFileSecurity(
                str(path), security.DACL_SECURITY_INFORMATION
            )
            return security.ConvertSecurityDescriptorToStringSecurityDescriptor(
                descriptor,
                security.SDDL_REVISION_1,
                security.DACL_SECURITY_INFORMATION,
            )
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not read the target directory DACL."
            ) from exc

    def write_dacl_sddl(self, path: Path, sddl: str) -> None:
        if not self._allow_mutation:
            raise WindowsAclError(
                "pywin32 ACL mutation is disabled until handle-anchored transactional provisioning is available."
            )
        security = self._security
        try:
            descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                sddl, security.SDDL_REVISION_1
            )
            information = (
                security.DACL_SECURITY_INFORMATION
                | security.PROTECTED_DACL_SECURITY_INFORMATION
            )
            security.SetFileSecurity(str(path), information, descriptor)
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not apply the requested protected DACL."
            ) from exc
