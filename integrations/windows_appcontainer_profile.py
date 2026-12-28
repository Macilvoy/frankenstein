"""Manage execution-scoped and persistent task-scoped Windows AppContainer profiles."""
from __future__ import annotations

import ctypes
import hashlib
import os
import re
from ctypes import wintypes
from uuid import UUID


class WindowsAppContainerProfileError(RuntimeError):
    """An execution- or task-scoped AppContainer profile could not be safely managed."""


_NAME_RE = re.compile(r"^frankenstein-(?:[0-9a-f]{32}|task-[0-9a-f]{32})$")


class WindowsAppContainerProfile:
    """Own an execution-scoped or persistent task-scoped AppContainer profile.

    Execution profiles are unique and deleted after the process Job Object
    closes. Task profiles use a stable task-derived name and retain private
    LocalState across attempts. Permanent task removal must explicitly call
    delete_for_task; worker shutdown must not delete task profiles.
    """

    def __init__(
        self,
        name: str,
        package_sid: str,
        *,
        api=None,
        delete_on_close: bool = True,
    ) -> None:
        self.name = name
        self.package_sid = package_sid
        self._api = api
        self._delete_on_close = delete_on_close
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

    @classmethod
    def create_for_task(cls, task_id: str, *, api=None) -> "WindowsAppContainerProfile":
        if (
            not isinstance(task_id, str)
            or not task_id
            or len(task_id) > 256
            or task_id in {".", ".."}
            or "/" in task_id
            or chr(92) in task_id
            or any(ord(character) < 32 for character in task_id)
        ):
            raise WindowsAppContainerProfileError("task_id must be a safe, non-empty identifier.")
        name = "frankenstein-task-" + hashlib.sha256(
            task_id.encode("utf-8")
        ).hexdigest()[:32]
        if not _NAME_RE.fullmatch(name):
            raise WindowsAppContainerProfileError("Task AppContainer profile name is invalid.")
        native = api or _WindowsAppContainerProfileApi()
        try:
            sid = native.create_or_open_profile(name)
        except Exception:
            raise WindowsAppContainerProfileError(
                "Task AppContainer profile could not be created or reopened."
            ) from None
        if not isinstance(sid, str) or not sid.startswith("S-1-15-2-"):
            raise WindowsAppContainerProfileError("Windows returned an invalid AppContainer package SID.")
        return cls(name, sid, api=native, delete_on_close=False)

    @classmethod
    def delete_for_task(cls, task_id: str, *, api=None) -> None:
        if (
            not isinstance(task_id, str)
            or not task_id
            or len(task_id) > 256
            or task_id in {".", ".."}
            or "/" in task_id
            or chr(92) in task_id
            or any(ord(character) < 32 for character in task_id)
        ):
            raise WindowsAppContainerProfileError("task_id must be a safe, non-empty identifier.")
        name = "frankenstein-task-" + hashlib.sha256(
            task_id.encode("utf-8")
        ).hexdigest()[:32]
        if not _NAME_RE.fullmatch(name):
            raise WindowsAppContainerProfileError("Task AppContainer profile name is invalid.")
        native = api or _WindowsAppContainerProfileApi()
        try:
            native.delete_profile(name)
        except Exception:
            raise WindowsAppContainerProfileError(
                "Task AppContainer profile could not be deleted."
            ) from None

    @property
    def local_app_data_path(self) -> str:
        getter = getattr(self._api, "get_appcontainer_folder_path", None)
        if not callable(getter):
            raise WindowsAppContainerProfileError(
                "AppContainer local application data path is unavailable."
            )
        path = getter(self.package_sid)
        if not isinstance(path, str) or not os.path.isabs(path):
            raise WindowsAppContainerProfileError(
                "Windows returned an invalid AppContainer local application data path."
            )
        return path

    def close(self) -> None:
        if self._closed:
            return
        if self._delete_on_close:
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
        self.userenv.DeriveAppContainerSidFromAppContainerName.argtypes = [
            wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.userenv.DeriveAppContainerSidFromAppContainerName.restype = wintypes.LONG
        self.userenv.GetAppContainerFolderPath.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR),
        ]
        self.userenv.GetAppContainerFolderPath.restype = wintypes.LONG
        self.ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        self.ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        self.ole32.CoTaskMemFree.restype = None
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self.advapi32.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR),
        ]
        self.advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
        self.advapi32.ConvertStringSidToSidW.argtypes = [
            wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
        ]
        self.advapi32.ConvertStringSidToSidW.restype = wintypes.BOOL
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

    def create_or_open_profile(self, name: str) -> str:
        sid = ctypes.c_void_p()
        result = self.userenv.CreateAppContainerProfile(
            name, "Frankenstein task", "Task-scoped isolated harness profile",
            None, 0, ctypes.byref(sid),
        )
        if result != 0:
            if (result & 0xFFFFFFFF) != self.HRESULT_ALREADY_EXISTS:
                raise WindowsAppContainerProfileError(
                    f"CreateAppContainerProfile failed (HRESULT 0x{result & 0xFFFFFFFF:08X})."
                )
            if sid:
                self.advapi32.FreeSid(sid)
                sid = ctypes.c_void_p()
            result = self.userenv.DeriveAppContainerSidFromAppContainerName(
                name, ctypes.byref(sid),
            )
            if result != 0:
                raise WindowsAppContainerProfileError(
                    f"DeriveAppContainerSidFromAppContainerName failed (HRESULT 0x{result & 0xFFFFFFFF:08X})."
                )
        if not sid:
            raise WindowsAppContainerProfileError("AppContainer profile returned no SID.")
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

    def get_appcontainer_folder_path(self, package_sid: str) -> str:
        sid = ctypes.c_void_p()
        if not self.advapi32.ConvertStringSidToSidW(
            package_sid, ctypes.byref(sid),
        ):
            raise WindowsAppContainerProfileError(
                f"ConvertStringSidToSidW failed (Windows error {ctypes.get_last_error()})."
            )
        path = wintypes.LPWSTR()
        try:
            result = self.userenv.GetAppContainerFolderPath(
                sid, ctypes.byref(path),
            )
            if result != 0:
                raise WindowsAppContainerProfileError(
                    f"GetAppContainerFolderPath failed (HRESULT 0x{result & 0xFFFFFFFF:08X})."
                )
            if not path.value:
                raise WindowsAppContainerProfileError(
                    "GetAppContainerFolderPath returned an empty path."
                )
            return path.value
        finally:
            if path:
                self.ole32.CoTaskMemFree(ctypes.cast(path, ctypes.c_void_p))
            if sid:
                self.kernel32.LocalFree(ctypes.cast(sid, ctypes.c_void_p))

    def delete_profile(self, name: str) -> None:
        result = self.userenv.DeleteAppContainerProfile(name)
        if result != 0:
            raise WindowsAppContainerProfileError(
                f"DeleteAppContainerProfile failed (HRESULT 0x{result & 0xFFFFFFFF:08X})."
            )
