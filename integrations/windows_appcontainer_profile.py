"""Short-lived Windows AppContainer profile ownership for one harness execution."""
from __future__ import annotations

import ctypes
import os
import re
from ctypes import wintypes
from uuid import UUID


class WindowsAppContainerProfileError(RuntimeError):
    """A per-execution AppContainer profile could not be safely managed."""


_NAME_RE = re.compile(r"^frankenstein-[0-9a-f]{32}$")


class WindowsAppContainerProfile:
    """Create and own a unique AppContainer profile and its package SID.

    The profile is created before the harness process and deleted only after
    the process Job Object has been closed. Existing profiles are never adopted:
    a collision is treated as an integrity failure.
    """

    def __init__(self, name: str, package_sid: str, *, api=None) -> None:
        self.name = name
        self.package_sid = package_sid
        self._api = api
        self._closed = False

    @classmethod
    def create(cls, execution_id: str, *, api=None) -> "WindowsAppContainerProfile":
        try:
            UUID(hex=execution_id)
        except (TypeError, ValueError, AttributeError):
            raise WindowsAppContainerProfileError("execution_id must be UUID hex.") from None
        if not isinstance(execution_id, str) or len(execution_id) != 32 or execution_id.lower() != execution_id:
            raise WindowsAppContainerProfileError("execution_id must be lowercase UUID hex.")
        name = "frankenstein-" + execution_id
        if not _NAME_RE.fullmatch(name):
            raise WindowsAppContainerProfileError("AppContainer profile name is invalid.")
        native = api or _WindowsAppContainerProfileApi()
        sid = native.create_profile(name)
        if not isinstance(sid, str) or not sid.startswith("S-1-15-2-"):
            try:
                native.delete_profile(name)
            except Exception:
                pass
            raise WindowsAppContainerProfileError("Windows returned an invalid AppContainer package SID.")
        return cls(name, sid, api=native)

    def close(self) -> None:
        if self._closed:
            return
        self._api.delete_profile(self.name)
        self._closed = True

    def __enter__(self) -> "WindowsAppContainerProfile":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


class _WindowsAppContainerProfileApi:
    HRESULT_ALREADY_EXISTS = 0x800700B7

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("AppContainer profiles are available only on Windows.")
        self.userenv = ctypes.WinDLL("userenv", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.userenv.CreateAppContainerProfile.argtypes = [
            wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
            ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.userenv.CreateAppContainerProfile.restype = wintypes.LONG
        self.userenv.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
        self.userenv.DeleteAppContainerProfile.restype = wintypes.LONG
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self.advapi32.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR),
        ]
        self.advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        self.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self.kernel32.LocalFree.restype = ctypes.c_void_p
        self.advapi32.FreeSid.argtypes = [ctypes.c_void_p]
        self.advapi32.FreeSid.restype = ctypes.c_void_p

    def create_profile(self, name: str) -> str:
        sid = ctypes.c_void_p()
        result = self.userenv.CreateAppContainerProfile(
            name, "Frankenstein execution", "Isolated harness execution",
            None, 0, ctypes.byref(sid),
        )
        if result != 0:
            if (result & 0xFFFFFFFF) == self.HRESULT_ALREADY_EXISTS:
                raise WindowsAppContainerProfileError(
                    "An AppContainer profile with this execution identity already exists."
                )
            raise WindowsAppContainerProfileError(
                f"CreateAppContainerProfile failed (HRESULT 0x{result & 0xFFFFFFFF:08X})."
            )
        if not sid:
            raise WindowsAppContainerProfileError("CreateAppContainerProfile returned no SID.")
        text_sid = wintypes.LPWSTR()
        try:
            if not self.advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text_sid)):
                raise WindowsAppContainerProfileError(
                    f"ConvertSidToStringSidW failed (Windows error {ctypes.get_last_error()})."
                )
            return text_sid.value
        finally:
            if text_sid:
                self.kernel32.LocalFree(ctypes.cast(text_sid, ctypes.c_void_p))
            self.advapi32.FreeSid(sid)

    def delete_profile(self, name: str) -> None:
        result = self.userenv.DeleteAppContainerProfile(name)
        if result != 0:
            raise WindowsAppContainerProfileError(
                f"DeleteAppContainerProfile failed (HRESULT 0x{result & 0xFFFFFFFF:08X})."
            )
