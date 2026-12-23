"""Concrete pywin32 adapter for handle-anchored directory DACL operations.

The adapter opens a local drive root, then opens each descendant relative to its
validated parent handle using NtCreateFile. Each child is opened as a directory
without following its reparse point. Mutation remains disabled by default and
behind the provisioning transaction and durable-journal gates.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from integrations.windows_acl import WindowsAclError
from integrations.windows_acl_handles import (
    WindowsDirectoryIdentity,
    WindowsDirectoryHandle,
    WindowsHandleAclAdapter,
)
from integrations.windows_acl_pywin32 import PyWin32WindowsAclAdapter


class _PyWin32DirectoryHandle:
    """Owns one pywin32 handle and closes it exactly once."""

    def __init__(self, raw_handle: Any) -> None:
        self.raw_handle = raw_handle
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.raw_handle.Close()


class PyWin32WindowsHandleAclAdapter(
    PyWin32WindowsAclAdapter, WindowsHandleAclAdapter
):
    """Handle-based implementation of the Windows ACL adapter contract.

    CreateFile requests READ_CONTROL and WRITE_DAC, opens directories with
    BACKUP_SEMANTICS, and uses OPEN_REPARSE_POINT so the final component itself
    is inspected rather than transparently traversed. No path-based security
    operation is used by the handle methods.
    """

    def __init__(
        self,
        *,
        allow_mutation: bool = False,
        win32security: Any | None = None,
        win32file: Any | None = None,
        win32con: Any | None = None,
        relative_opener: Any | None = None,
    ) -> None:
        super().__init__(
            allow_mutation=allow_mutation,
            win32security=win32security,
            win32file=win32file,
        )
        if win32con is None:
            if os.name != "nt":
                raise OSError("The pywin32 handle ACL adapter is available only on Windows.")
            try:
                import win32con as _win32con
            except ImportError as exc:
                raise RuntimeError(
                    "Install the optional windows-service dependencies for Windows ACL support."
                ) from exc
            win32con = _win32con
        self._constants = win32con
        if relative_opener is None:
            if os.name != "nt":
                raise OSError("A native relative opener is required outside Windows.")
            import pywintypes
            from integrations.windows_nt_relative_open import NativeWindowsRelativeDirectoryOpener

            relative_opener = NativeWindowsRelativeDirectoryOpener(
                win32con=win32con,
                handle_factory=pywintypes.HANDLE,
            )
        self._relative_opener = relative_opener

    def open_directory(self, path: Path) -> WindowsDirectoryHandle:
        file = self._file
        constants = self._constants
        desired_access = (
            constants.READ_CONTROL | constants.WRITE_DAC | 0x00000080 | 0x00000001
        )
        share_mode = (
            file.FILE_SHARE_READ | file.FILE_SHARE_WRITE | file.FILE_SHARE_DELETE
        )
        flags = file.FILE_FLAG_BACKUP_SEMANTICS | file.FILE_FLAG_OPEN_REPARSE_POINT
        try:
            handle = file.CreateFile(
                str(path),
                desired_access,
                share_mode,
                None,
                file.OPEN_EXISTING,
                flags,
                None,
            )
            return _PyWin32DirectoryHandle(handle)
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not open the ACL target as a directory handle."
            ) from exc

    @staticmethod
    def _raw(handle: WindowsDirectoryHandle) -> Any:
        if not isinstance(handle, _PyWin32DirectoryHandle) or handle._closed:
            raise WindowsAclError("The Windows directory handle is invalid or closed.")
        return handle.raw_handle

    def _handle_information(self, handle: WindowsDirectoryHandle) -> tuple[Any, ...]:
        try:
            return self._file.GetFileInformationByHandle(self._raw(handle))
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not inspect the open directory handle."
            ) from exc

    def open_directory_root(self, root: str) -> WindowsDirectoryHandle:
        # Open the volume root with Win32; descendants use native relative opens.
        import re
        if not isinstance(root, str) or re.fullmatch(r"[A-Za-z]:\\", root) is None:
            raise WindowsAclError("Only local drive-letter filesystem roots are supported.")
        file = self._file
        try:
            raw = file.CreateFile(
                root,
                0x00000080 | 0x00000020 | 0x00100000 | 0x00000001,
                file.FILE_SHARE_READ | file.FILE_SHARE_WRITE | file.FILE_SHARE_DELETE,
                None,
                file.OPEN_EXISTING,
                file.FILE_FLAG_BACKUP_SEMANTICS | file.FILE_FLAG_OPEN_REPARSE_POINT,
                None,
            )
            return _PyWin32DirectoryHandle(raw)
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not open the trusted filesystem root."
            ) from exc

    def open_directory_child(
        self, parent: WindowsDirectoryHandle, name: str, *, final: bool = True
    ) -> WindowsDirectoryHandle:
        try:
            raw_parent = self._raw(parent)
            if final:
                desired = (
                    self._constants.READ_CONTROL
                    | self._constants.WRITE_DAC
                    | 0x00000080
                    | 0x00000001
                    | 0x00000020
                    | 0x00100000
                )
            else:
                # Ancestors are traversal anchors only. Do not request DACL
                # access on directories such as C:\\Users.
                desired = 0x00000080 | 0x00000001 | 0x00000020 | 0x00100000
            child = self._relative_opener.open_child(
                raw_parent, name, desired_access=desired
            )
            return _PyWin32DirectoryHandle(child)
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not open a child relative to its trusted parent handle."
            ) from exc

    def open_directory_child_readonly(
        self, parent: WindowsDirectoryHandle, name: str
    ) -> WindowsDirectoryHandle:
        """Open a directory for identity and DACL reads without WRITE_DAC."""
        try:
            raw_parent = self._raw(parent)
            desired = (
                self._constants.READ_CONTROL
                | 0x00000080
                | 0x00000001
                | 0x00000020
                | 0x00100000
            )
            child = self._relative_opener.open_child(
                raw_parent, name, desired_access=desired
            )
            return _PyWin32DirectoryHandle(child)
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not open a read-only child relative to its trusted parent handle."
            ) from exc

    def open_file_child(
        self, parent: WindowsDirectoryHandle, name: str, *, desired_access: int
    ) -> WindowsDirectoryHandle:
        """Open an existing regular-file child relative to a verified directory."""
        try:
            raw_parent = self._raw(parent)
            child = self._relative_opener.open_file_child(
                raw_parent, name, desired_access=desired_access
            )
            return _PyWin32DirectoryHandle(child)
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not open a file relative to its trusted parent handle."
            ) from exc


    def create_directory_child(
        self, parent: WindowsDirectoryHandle, name: str, *, desired_access: int
    ) -> WindowsDirectoryHandle:
        """Create a new directory relative to the verified parent handle."""
        try:
            raw_parent = self._raw(parent)
            child = self._relative_opener.create_directory_child(
                raw_parent, name, desired_access=desired_access
            )
            return _PyWin32DirectoryHandle(child)
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not create a directory relative to its trusted parent handle."
            ) from exc


    def enumerate_child_names(self, directory: WindowsDirectoryHandle) -> tuple[str, ...]:
        """Enumerate children through the already-open directory handle."""
        try:
            return self._relative_opener.enumerate_child_names(self._raw(directory))
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not enumerate children through the trusted directory handle."
            ) from exc

    def create_file_child(
        self, parent: WindowsDirectoryHandle, name: str, *, desired_access: int
    ) -> WindowsDirectoryHandle:
        """Create a new file relative to the verified directory handle."""
        try:
            raw_parent = self._raw(parent)
            child = self._relative_opener.create_file_child(
                raw_parent, name, desired_access=desired_access
            )
            return _PyWin32DirectoryHandle(child)
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not create a file relative to its trusted parent handle."
            ) from exc

    def file_handle_identity(self, handle: WindowsDirectoryHandle) -> WindowsDirectoryIdentity:
        """Return volume/file identity from the already-open file handle."""
        return self.handle_identity(handle)

    def file_handle_is_regular(self, handle: WindowsDirectoryHandle) -> bool:
        attributes = int(self._handle_information(handle)[0])
        return not bool(attributes & self._file.FILE_ATTRIBUTE_DIRECTORY)

    def file_handle_is_reparse_point(self, handle: WindowsDirectoryHandle) -> bool:
        return self.handle_is_reparse_point(handle)

    def read_file_handle_dacl_sddl(self, handle: WindowsDirectoryHandle) -> str:
        """Read a file DACL through its open handle, never by pathname."""
        return self.read_handle_dacl_sddl(handle)

    def file_handle_open_fd(self, handle: WindowsDirectoryHandle, flags: int) -> int:
        """Return a short-lived CRT descriptor backed by a duplicate of this handle.

        The lease retains the original verified handle. The duplicate refers to
        the same file object and is closed by os.close after each operation.
        """
        if not isinstance(flags, int) or isinstance(flags, bool):
            raise WindowsAclError("A valid descriptor access mode is required.")
        try:
            import msvcrt
            import win32api
            raw = self._raw(handle)
            process = win32api.GetCurrentProcess()
            duplicate = win32api.DuplicateHandle(
                process, raw, process, 0, False,
                0x00000002,
            )
            # PyHANDLE owns its native handle and closes it on destruction.
            # Transfer ownership to the CRT descriptor explicitly; converting
            # with int() alone leaves the wrapper owning (and closing) it.
            detach = getattr(duplicate, "Detach", None)
            if not callable(detach):
                raise TypeError("DuplicateHandle did not return an owned PyHANDLE.")
            duplicate_value = int(detach())
            try:
                return msvcrt.open_osfhandle(
                    duplicate_value, flags | getattr(os, "O_BINARY", 0)
                )
            except Exception:
                win32api.CloseHandle(duplicate_value)
                raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not create a descriptor from the verified file handle."
            ) from exc


    def handle_identity(self, handle: WindowsDirectoryHandle) -> WindowsDirectoryIdentity:
        info = self._handle_information(handle)
        # pywin32 tuple: attributes, three FILETIMEs, volume serial, size high/low,
        # link count, file index high, file index low.
        return WindowsDirectoryIdentity(
            volume_serial=int(info[4]),
            file_index=(int(info[8]) << 32) | int(info[9]),
        )

    def handle_is_directory(self, handle: WindowsDirectoryHandle) -> bool:
        attributes = int(self._handle_information(handle)[0])
        return bool(attributes & self._file.FILE_ATTRIBUTE_DIRECTORY)

    def handle_is_reparse_point(self, handle: WindowsDirectoryHandle) -> bool:
        attributes = int(self._handle_information(handle)[0])
        return bool(attributes & 0x00000400)

    def read_handle_dacl_sddl(self, handle: WindowsDirectoryHandle) -> str:
        security = self._security
        try:
            descriptor = security.GetSecurityInfo(
                self._raw(handle),
                security.SE_FILE_OBJECT,
                security.DACL_SECURITY_INFORMATION,
            )
            # Convert only the DACL, then read the control bit from the
            # descriptor itself. PROTECTED_DACL_SECURITY_INFORMATION is a
            # SetSecurityInfo flag, not a GetSecurityInfo query flag.
            sddl = security.ConvertSecurityDescriptorToStringSecurityDescriptor(
                descriptor,
                security.SDDL_REVISION_1,
                security.DACL_SECURITY_INFORMATION,
            )
            control, _revision = descriptor.GetSecurityDescriptorControl()
            protected = bool(int(control) & 0x1000)  # SE_DACL_PROTECTED
            if not isinstance(sddl, str) or not sddl.startswith("D:"):
                raise WindowsAclError("Windows returned an invalid DACL representation.")
            suffix = sddl[2:].removeprefix("P")
            return ("D:P" if protected else "D:") + suffix
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not read the DACL from the open directory handle."
            ) from exc

    def write_file_handle_dacl_sddl(
        self, handle: WindowsDirectoryHandle, sddl: str
    ) -> None:
        """Protect a newly-created regular file through its open WRITE_DAC handle.

        This narrow operation is used only before a create transaction writes
        file contents. It never resolves a pathname or changes a directory.
        """
        security = self._security
        try:
            if not self.file_handle_is_regular(handle):
                raise WindowsAclError("Only a regular file handle can receive a file DACL.")
            descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                sddl, security.SDDL_REVISION_1
            )
            dacl = descriptor.GetSecurityDescriptorDacl()
            if dacl is None:
                raise WindowsAclError("A NULL DACL is never accepted for supervisor files.")
            security.SetSecurityInfo(
                self._raw(handle), security.SE_FILE_OBJECT,
                security.DACL_SECURITY_INFORMATION
                | security.PROTECTED_DACL_SECURITY_INFORMATION,
                None, None, dacl, None,
            )
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not protect the DACL on the newly-created file handle."
            ) from exc

    def write_handle_dacl_sddl(
        self, handle: WindowsDirectoryHandle, sddl: str
    ) -> None:
        if not self._allow_mutation:
            raise WindowsAclError(
                "pywin32 handle ACL mutation is disabled until durable provisioning recovery is available."
            )
        security = self._security
        try:
            descriptor = security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                sddl, security.SDDL_REVISION_1
            )
            dacl = descriptor.GetSecurityDescriptorDacl()
            if dacl is None:
                raise WindowsAclError("A NULL DACL is never accepted for provisioning.")
            information = (
                security.DACL_SECURITY_INFORMATION
                | security.PROTECTED_DACL_SECURITY_INFORMATION
            )
            security.SetSecurityInfo(
                self._raw(handle),
                security.SE_FILE_OBJECT,
                information,
                None,
                None,
                dacl,
                None,
            )
        except WindowsAclError:
            raise
        except Exception as exc:
            raise WindowsAclError(
                "Windows could not apply the protected DACL through the open directory handle."
            ) from exc
