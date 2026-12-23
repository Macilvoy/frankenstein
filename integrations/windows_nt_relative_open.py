"""Native Windows directory-relative opens for trusted-parent traversal.

Uses NtCreateFile with OBJECT_ATTRIBUTES.RootDirectory. The caller must retain
the parent directory handle until the returned child has been validated.
"""
from __future__ import annotations

import ctypes
import os
import re
from typing import Any


_DRIVE_ROOT = re.compile(r"^[A-Za-z]:\\$")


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
    FILE_CREATE = 2
    FILE_DIRECTORY_FILE = 0x00000001
    FILE_NON_DIRECTORY_FILE = 0x00000040
    FILE_SYNCHRONOUS_IO_NONALERT = 0x00000020
    FILE_OPEN_REPARSE_POINT = 0x00200000
    FILE_SHARE_ALL = 0x00000007
    SYNCHRONIZE = 0x00100000
    FILE_TRAVERSE = 0x00000020
    FILE_READ_ATTRIBUTES = 0x00000080
    FILE_LIST_DIRECTORY = 0x00000001

    def __init__(
        self,
        *,
        win32con: Any,
        handle_factory: Any,
        ntdll: Any | None = None,
    ) -> None:
        if os.name != "nt" and ntdll is None:
            raise OSError("Native Windows relative opens are available only on Windows.")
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

    def _nt_open(
        self, root_directory: int | None, name: str, desired: int,
        *, options: int | None = None, disposition: int = FILE_OPEN,
        share_access: int = FILE_SHARE_ALL, file_attributes: int = 0,
    ) -> Any:
        buffer = ctypes.create_unicode_buffer(name)
        encoded_length = len(name.encode("utf-16-le"))
        if encoded_length > 0xFFFC:
            raise ValueError("Directory name is too long.")
        unicode_name = _UnicodeString(
            encoded_length,
            encoded_length + 2,
            ctypes.cast(buffer, ctypes.c_void_p),
        )
        attributes = _ObjectAttributes(
            ctypes.sizeof(_ObjectAttributes),
            ctypes.c_void_p(root_directory) if root_directory is not None else None,
            ctypes.pointer(unicode_name),
            self.OBJ_CASE_INSENSITIVE,
            None,
            None,
        )
        io_status = _IoStatusBlock()
        result = ctypes.c_void_p()
        if options is None:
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
            file_attributes,
            share_access,
            disposition,
            options,
            None,
            0,
        )
        if status < 0:
            raise OSError("NtCreateFile could not open the requested directory.")
        if not result.value:
            raise OSError("NtCreateFile returned an invalid directory handle.")
        return self._handle_factory(int(result.value))

    def open_root(self, root: str) -> Any:
        if not isinstance(root, str) or not _DRIVE_ROOT.fullmatch(root):
            raise ValueError("Only local drive-letter volume roots are supported.")
        desired = (
            self._con.READ_CONTROL
            | self._con.WRITE_DAC
            | self.FILE_READ_ATTRIBUTES
            | self.FILE_LIST_DIRECTORY
            | self.FILE_TRAVERSE
            | self.SYNCHRONIZE
        )
        return self._nt_open(None, "\\??\\" + root, desired)

    def open_child(
        self, parent: Any, name: str, desired_access: int | None = None
    ) -> Any:
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or any(char in name for char in ("/", "\\", ":", "\x00"))
            or name.endswith((" ", "."))
        ):
            raise ValueError("A single safe directory component is required.")
        desired = desired_access
        if desired is None:
            desired = (
                self._con.READ_CONTROL
                | self._con.WRITE_DAC
                | self.FILE_READ_ATTRIBUTES
                | self.FILE_LIST_DIRECTORY
                | self.FILE_TRAVERSE
                | self.SYNCHRONIZE
            )
        return self._nt_open(int(parent), name, desired)



    def create_directory_child(
        self, parent: Any, name: str, *, desired_access: int
    ) -> Any:
        """Create a new directory relative to a trusted parent handle.

        FILE_CREATE refuses an existing child. The returned handle refers to
        the newly created directory itself and does not follow reparse points.
        """
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or any(char in name for char in ("/", chr(92), ":", "\x00"))
            or name.endswith((" ", "."))
        ):
            raise ValueError("A single safe directory component is required.")
        if not isinstance(desired_access, int) or isinstance(desired_access, bool) or desired_access <= 0:
            raise ValueError("An explicit positive directory access mask is required.")
        return self._nt_open(
            int(parent),
            name,
            desired_access,
            options=(
                self.FILE_DIRECTORY_FILE
                | self.FILE_OPEN_REPARSE_POINT
                | self.FILE_SYNCHRONOUS_IO_NONALERT
            ),
            disposition=self.FILE_CREATE,
            share_access=self.FILE_SHARE_ALL,
            file_attributes=0x00000010,
        )

    def open_file_child(self, parent: Any, name: str, *, desired_access: int) -> Any:
        """Open one existing non-directory child without following reparse points.

        Access is explicit so callers cannot accidentally inherit the broader
        directory ACL mutation mask. The returned handle is parent-relative;
        the caller must retain the parent handle for the operation's lifetime.
        """
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or any(char in name for char in ("/", chr(92), ":", "\x00"))
            or name.endswith((" ", "."))
        ):
            raise ValueError("A single safe file component is required.")
        if not isinstance(desired_access, int) or isinstance(desired_access, bool) or desired_access <= 0:
            raise ValueError("An explicit positive file access mask is required.")
        return self._nt_open(
            int(parent),
            name,
            desired_access,
            options=(
                self.FILE_NON_DIRECTORY_FILE
                | self.FILE_OPEN_REPARSE_POINT
                | self.FILE_SYNCHRONOUS_IO_NONALERT
            ),
        )


    def create_file_child(
        self, parent: Any, name: str, *, desired_access: int
    ) -> Any:
        """Create a new non-directory child relative to a trusted parent handle.

        FILE_CREATE refuses an existing name (no overwrite race). Share access
        is zero so readers cannot observe the file while its creator is writing.
        The file inherits the already-verified parent directory DACL.
        """
        if (
            not isinstance(name, str)
            or not name
            or name in (".", "..")
            or any(char in name for char in ("/", chr(92), ":", "\\x00"))
            or name.endswith((" ", "."))
        ):
            raise ValueError("A single safe file component is required.")
        if not isinstance(desired_access, int) or isinstance(desired_access, bool) or desired_access <= 0:
            raise ValueError("An explicit positive file access mask is required.")
        return self._nt_open(
            int(parent),
            name,
            desired_access,
            options=(
                self.FILE_NON_DIRECTORY_FILE
                | self.FILE_OPEN_REPARSE_POINT
                | self.FILE_SYNCHRONOUS_IO_NONALERT
            ),
            disposition=self.FILE_CREATE,
            share_access=0,
        )


    def enumerate_child_names(self, directory: Any) -> tuple[str, ...]:
        """Enumerate names using NtQueryDirectoryFile on an already-open directory handle."""
        query = self._ntdll.NtQueryDirectoryFile
        query.restype = ctypes.c_long
        query.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(_IoStatusBlock), ctypes.c_void_p, ctypes.c_ulong,
            ctypes.c_int, ctypes.c_ubyte, ctypes.c_void_p, ctypes.c_ubyte,
        ]
        buffer_size = 64 * 1024
        names: list[str] = []
        total_name_bytes = 0
        restart = 1
        while True:
            buffer = ctypes.create_string_buffer(buffer_size)
            io_status = _IoStatusBlock()
            status = query(
                ctypes.c_void_p(int(directory)), None, None, None,
                ctypes.byref(io_status), ctypes.cast(buffer, ctypes.c_void_p),
                buffer_size, 12, 0, None, restart,
            )
            restart = 0
            status_value = int(status) & 0xFFFFFFFF
            if status_value == 0x80000006:
                break
            if status_value not in (0, 0x80000005):
                raise OSError("NtQueryDirectoryFile could not enumerate the trusted directory.")
            information = int(io_status.Information)
            if information <= 0 or information > buffer_size:
                raise OSError("NtQueryDirectoryFile returned an invalid information length.")
            raw = buffer.raw[:information]
            offset = 0
            while True:
                if offset + 12 > len(raw):
                    raise OSError("Directory enumeration returned a truncated entry.")
                next_offset, _file_index, name_length = __import__("struct").unpack_from("<III", raw, offset)
                if name_length % 2 or name_length > len(raw) - offset - 12:
                    raise OSError("Directory enumeration returned an invalid filename length.")
                encoded_name = raw[offset + 12:offset + 12 + name_length]
                name = encoded_name.decode("utf-16-le", errors="strict")
                if name not in (".", ".."):
                    if (not name or any(ch in name for ch in ("/", chr(92), ":", "\x00"))
                            or name.endswith((" ", "."))):
                        raise OSError("Directory enumeration returned an unsafe child name.")
                    names.append(name)
                    total_name_bytes += name_length
                    if len(names) > 100000 or total_name_bytes > 16 * 1024 * 1024:
                        raise OSError("Directory enumeration exceeded its safety limits.")
                if next_offset == 0:
                    break
                if next_offset < 12 or offset + next_offset > len(raw):
                    raise OSError("Directory enumeration returned an invalid entry offset.")
                offset += next_offset
            if status_value == 0x80000005 and not names:
                raise OSError("Directory enumeration overflowed without a complete entry.")
        return tuple(names)
