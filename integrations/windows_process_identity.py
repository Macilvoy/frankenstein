"""Handle-bound Windows process identity inspection.

The inspector opens a process once and derives its creation time and image
identity from that retained kernel handle. It never treats a PID as identity
and never terminates or attaches to a process.
"""
from __future__ import annotations

import ctypes
import ntpath
import os
from dataclasses import dataclass
from typing import Any


class WindowsProcessIdentityError(RuntimeError):
    """A process could not be identified safely."""


@dataclass(frozen=True, slots=True)
class WindowsProcessIdentity:
    pid: int
    creation_time_100ns: int
    image_path: str
    image_volume_serial: int
    image_file_index: int

    def __post_init__(self) -> None:
        if type(self.pid) is not int or self.pid <= 0:
            raise WindowsProcessIdentityError("Process ID must be positive.")
        if type(self.creation_time_100ns) is not int or self.creation_time_100ns <= 0:
            raise WindowsProcessIdentityError("Process creation time must be positive.")
        if not isinstance(self.image_path, str) or not ntpath.isabs(self.image_path):
            raise WindowsProcessIdentityError("Process image path must be absolute.")
        if type(self.image_volume_serial) is not int or self.image_volume_serial < 0:
            raise WindowsProcessIdentityError("Image volume identity is invalid.")
        if type(self.image_file_index) is not int or self.image_file_index < 0:
            raise WindowsProcessIdentityError("Image file identity is invalid.")


def _canonical_image_path(value: str) -> str:
    return ntpath.normcase(ntpath.normpath(value))


class WindowsProcessIdentityInspector:
    """Inspect and compare process identity through a single retained OS handle.

    A backend is injectable for deterministic tests. The production backend
    uses OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION), GetProcessTimes,
    QueryFullProcessImageNameW, and a no-follow executable file handle.
    """

    def __init__(self, backend: Any | None = None) -> None:
        if backend is None:
            if os.name != "nt":
                raise OSError("Native process identity inspection is Windows-only.")
            backend = _CtypesWindowsProcessBackend()
        self._backend = backend

    def inspect(self, pid: int) -> WindowsProcessIdentity:
        if type(pid) is not int or pid <= 0:
            raise WindowsProcessIdentityError("Process ID must be a positive integer.")
        handle = None
        try:
            handle = self._backend.open_process(pid)
            creation = self._backend.process_creation_time_100ns(handle)
            image_path = self._backend.process_image_path(handle)
            volume, file_index, is_reparse = self._backend.image_file_identity(image_path)
            if is_reparse:
                raise WindowsProcessIdentityError("Process image resolves to a reparse point.")
            return WindowsProcessIdentity(
                pid=pid,
                creation_time_100ns=creation,
                image_path=image_path,
                image_volume_serial=volume,
                image_file_index=file_index,
            )
        except WindowsProcessIdentityError:
            raise
        except Exception as exc:
            raise WindowsProcessIdentityError(
                "Windows could not establish process identity from its OS handle."
            ) from exc
        finally:
            if handle is not None:
                try:
                    self._backend.close_handle(handle)
                except Exception as exc:
                    # A close failure means handle ownership is uncertain; do
                    # not return an identity that callers might trust.
                    raise WindowsProcessIdentityError(
                        "Windows process identity handle could not be closed safely."
                    ) from exc

    def verify(
        self, pid: int, expected: WindowsProcessIdentity
    ) -> WindowsProcessIdentity:
        if not isinstance(expected, WindowsProcessIdentity):
            raise WindowsProcessIdentityError("Expected process identity is invalid.")
        actual = self.inspect(pid)
        if (
            actual.pid != expected.pid
            or actual.creation_time_100ns != expected.creation_time_100ns
            or _canonical_image_path(actual.image_path)
            != _canonical_image_path(expected.image_path)
            or actual.image_volume_serial != expected.image_volume_serial
            or actual.image_file_index != expected.image_file_index
        ):
            raise WindowsProcessIdentityError(
                "Process identity does not match the recorded PID, creation time, and executable file."
            )
        return actual


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_ulong), ("dwHighDateTime", ctypes.c_ulong)]


class _BY_HANDLE_FILE_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("dwFileAttributes", ctypes.c_ulong),
        ("ftCreationTime", _FILETIME),
        ("ftLastAccessTime", _FILETIME),
        ("ftLastWriteTime", _FILETIME),
        ("dwVolumeSerialNumber", ctypes.c_ulong),
        ("nFileSizeHigh", ctypes.c_ulong),
        ("nFileSizeLow", ctypes.c_ulong),
        ("nNumberOfLinks", ctypes.c_ulong),
        ("nFileIndexHigh", ctypes.c_ulong),
        ("nFileIndexLow", ctypes.c_ulong),
    ]


class _CtypesWindowsProcessBackend:
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    FILE_READ_ATTRIBUTES = 0x80
    FILE_SHARE_READ = 0x1
    FILE_SHARE_WRITE = 0x2
    FILE_SHARE_DELETE = 0x4
    OPEN_EXISTING = 3
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_ATTRIBUTE_REPARSE_POINT = 0x400
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    def __init__(self) -> None:
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        self._kernel.OpenProcess.restype = ctypes.c_void_p
        self._kernel.GetProcessTimes.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
            ctypes.POINTER(_FILETIME), ctypes.POINTER(_FILETIME),
        ]
        self._kernel.GetProcessTimes.restype = ctypes.c_int
        self._kernel.QueryFullProcessImageNameW.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong),
        ]
        self._kernel.QueryFullProcessImageNameW.restype = ctypes.c_int
        self._kernel.CreateFileW.argtypes = [
            ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
            ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
        ]
        self._kernel.CreateFileW.restype = ctypes.c_void_p
        self._kernel.GetFileInformationByHandle.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(_BY_HANDLE_FILE_INFORMATION),
        ]
        self._kernel.GetFileInformationByHandle.restype = ctypes.c_int
        self._kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self._kernel.CloseHandle.restype = ctypes.c_int

    @staticmethod
    def _raise(operation: str) -> None:
        error = ctypes.get_last_error()
        raise OSError(error, f"{operation} failed", None, error)

    def open_process(self, pid: int) -> int:
        handle = self._kernel.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            self._raise("OpenProcess")
        return int(handle)

    def process_creation_time_100ns(self, handle: int) -> int:
        created, exited, kernel, user = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if not self._kernel.GetProcessTimes(
            handle, ctypes.byref(created), ctypes.byref(exited),
            ctypes.byref(kernel), ctypes.byref(user),
        ):
            self._raise("GetProcessTimes")
        return (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)

    def process_image_path(self, handle: int) -> str:
        capacity = 32768
        buffer = ctypes.create_unicode_buffer(capacity)
        length = ctypes.c_ulong(capacity)
        if not self._kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
            self._raise("QueryFullProcessImageNameW")
        path = buffer.value
        if not path or not ntpath.isabs(path):
            raise WindowsProcessIdentityError("Windows returned an invalid process image path.")
        return path

    def image_file_identity(self, path: str) -> tuple[int, int, bool]:
        handle = self._kernel.CreateFileW(
            path,
            self.FILE_READ_ATTRIBUTES,
            self.FILE_SHARE_READ | self.FILE_SHARE_WRITE | self.FILE_SHARE_DELETE,
            None,
            self.OPEN_EXISTING,
            self.FILE_FLAG_OPEN_REPARSE_POINT,
            None,
        )
        if not handle or handle == self.INVALID_HANDLE_VALUE:
            self._raise("CreateFileW(process image)")
        try:
            info = _BY_HANDLE_FILE_INFORMATION()
            if not self._kernel.GetFileInformationByHandle(handle, ctypes.byref(info)):
                self._raise("GetFileInformationByHandle(process image)")
            index = (int(info.nFileIndexHigh) << 32) | int(info.nFileIndexLow)
            return (
                int(info.dwVolumeSerialNumber),
                index,
                bool(info.dwFileAttributes & self.FILE_ATTRIBUTE_REPARSE_POINT),
            )
        finally:
            if not self._kernel.CloseHandle(handle):
                self._raise("CloseHandle(process image)")

    def close_handle(self, handle: int) -> None:
        if not self._kernel.CloseHandle(handle):
            self._raise("CloseHandle(process)")
