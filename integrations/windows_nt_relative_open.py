"""Native Windows directory-relative opens for trusted-parent traversal.

Uses NtCreateFile with OBJECT_ATTRIBUTES.RootDirectory. The caller must retain
the parent directory handle until the returned child has been validated.
"""
from __future__ import annotations

import ctypes
import os
import re
from typing import Any


_DRIVE_ROOT = re.compile(r"^[A-Za-z]:\\?$")


class _UnicodeString(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ushort),
        ("MaximumLength", ctypes.c_ushort),
        ("Buffer", ctypes.c_void_p),
    ]


class _ObjectAttributes(ctypes.Structure):
    _fields_ = [
        ("Length", ctypes.c_ulong),
        ("RootDirectory", ctypes.c_void_p),
        ("ObjectName", ctypes.POINTER(_UnicodeString)),
        ("Attributes", ctypes.c_ulong),
        ("SecurityDescriptor", ctypes.c_void_p),
        ("SecurityQualityOfService", ctypes.c_void_p),
    ]


class _IoStatusBlock(ctypes.Structure):
    _fields_ = [("Status", ctypes.c_void_p), ("Information", ctypes.c_size_t)]


class NativeWindowsRelativeDirectoryOpener:
    """Open volume roots by Win32 and descendants by native parent-relative opens."""

    OBJ_CASE_INSENSITIVE = 0x00000040
    FILE_OPEN = 1
    FILE_DIRECTORY_FILE = 0x00000001
    FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
    FILE_OPEN_REPARSE_POINT = 0x00200000
    FILE_SHARE_ALL = 0x00000007
    SYNCHRONIZE = 0x00100000
    FILE_TRAVERSE = 0x00000020

    def __init__(
        self,
        *,
        win32file: Any,
        win32con: Any,
        handle_factory: Any,
        ntdll: Any | None = None,
    ) -> None:
        if os.name != "nt" and ntdll is None:
            raise OSError("Native Windows relative opens are available only on Windows.")
        self._file = win32file
        self._con = win32con
        self._handle_factory = handle_factory
        if ntdll is None:
            ntdll = ctypes.WinDLL("ntdll")
        self._ntdll = ntdll
        self._configure_native_call()

    def _configure_native_call(self) -> None:
        function = self._ntdll.NtCreateFile
        function.restype = ctypes.c_long
        function.argtypes = [
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_ulong,
            ctypes.POINTER(_ObjectAttributes),
            ctypes.POINTER(_IoStatusBlock),
            ctypes.c_void_p,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]

    def open_root(self, root: str) -> Any:
        if not isinstance(root, str) or not _DRIVE_ROOT.fullmatch(root):
            raise ValueError("Only local drive-letter volume roots are supported.")
        desired = (
            self._con.READ_CONTROL
            | self._con.WRITE_DAC
            | self._con.FILE_READ_ATTRIBUTES
            | self.FILE_TRAVERSE
        )
        flags = (
            self._file.FILE_FLAG_BACKUP_SEMANTICS
            | self._file.FILE_FLAG_OPEN_REPARSE_POINT
        )
        return self._file.CreateFile(
            root,
            desired,
            self._file.FILE_SHARE_READ
            | self._file.FILE_SHARE_WRITE
            | self._file.FILE_SHARE_DELETE,
            None,
            self._file.OPEN_EXISTING,
            flags,
            None,
        )

    def open_child(self, parent: Any, name: str) -> Any:
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or any(char in name for char in ("/", "\\\\", ":", "\\x00"))
            or name.endswith((" ", "."))
        ):
            raise ValueError("A single safe directory component is required.")

        buffer = ctypes.create_unicode_buffer(name)
        encoded_length = len(name.encode("utf-16-le"))
        if encoded_length > 0xFFFC:
            raise ValueError("Directory component is too long.")
        unicode_name = _UnicodeString(
            encoded_length,
            encoded_length + 2,
            ctypes.cast(buffer, ctypes.c_void_p),
        )
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes),
            ctypes.c_void_p(int(parent)),
            ctypes.pointer(unicode_name),
            self.OBJ_CASE_INSENSITIVE,
            None,
            None,
        )
        io_status = _IoStatusBlock()
        result = ctypes.c_void_p()
        desired = (
            self._con.READ_CONTROL
            | self._con.WRITE_DAC
            | self._con.FILE_READ_ATTRIBUTES
            | self.FILE_TRAVERSE
            | self.SYNCHRONIZE
        )
        options = (
            self.FILE_DIRECTORY_FILE
            | self.FILE_OPEN_REPARSE_POINT
            | self.FILE_SYNCHRONOUS_IO_NONALERT
        )
        status = self._ntdll.NtCreateFile(
            ctypes.byref(result),
            desired,
            ctypes.byref(attributes),
            ctypes.byref(io_status),
            None,
            0,
            self.FILE_SHARE_ALL,
            self.FILE_OPEN,
            options,
            None,
            0,
        )
        if status < 0:
            raise OSError("NtCreateFile could not open the child relative to its parent.")
        if not result.value:
            raise OSError("NtCreateFile returned an invalid directory handle.")
        return self._handle_factory(int(result.value))
