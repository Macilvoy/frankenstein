from __future__ import annotations

r"""Read-only inspection of the current Windows process security token.

Run from PowerShell:
    .\\.venv\\Scripts\\python.exe scripts\\windows_worker_token_identity.py

This diagnostic does not launch processes, change ACLs, create accounts, or
modify services. A Task Scheduler worker running as the interactive user is
expected not to have a Frankenstein service SID.
"""

import ctypes
import json
import os
from ctypes import wintypes
from typing import Any

TOKEN_QUERY = 0x0008
TOKEN_USER = 1
TOKEN_GROUPS = 2
TOKEN_PRIVILEGES = 3
TOKEN_RESTRICTED_SIDS = 11
TOKEN_INTEGRITY_LEVEL = 25
SE_GROUP_ENABLED = 0x00000004
SE_GROUP_USE_FOR_DENY_ONLY = 0x00000010


class SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]


class TOKEN_GROUPS_HEADER(ctypes.Structure):
    _fields_ = [("GroupCount", wintypes.DWORD), ("Groups", SID_AND_ATTRIBUTES * 1)]


class LUID(ctypes.Structure):
    _fields_ = [("LowPart", wintypes.DWORD), ("HighPart", wintypes.LONG)]


class LUID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Luid", LUID), ("Attributes", wintypes.DWORD)]


class TOKEN_PRIVILEGES_HEADER(ctypes.Structure):
    _fields_ = [("PrivilegeCount", wintypes.DWORD), ("Privileges", LUID_AND_ATTRIBUTES * 1)]


def _token_information(advapi32: Any, token: wintypes.HANDLE, kind: int) -> bytes:
    needed = wintypes.DWORD()
    advapi32.GetTokenInformation(token, kind, None, 0, ctypes.byref(needed))
    if not needed.value or needed.value > 1024 * 1024:
        raise OSError("GetTokenInformation returned an invalid buffer size.")
    buffer = ctypes.create_string_buffer(needed.value)
    if not advapi32.GetTokenInformation(
        token, kind, buffer, needed.value, ctypes.byref(needed)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    return buffer.raw[:needed.value]


def _sid_string(advapi32: Any, kernel32: Any, sid: int) -> str:
    value = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(
        ctypes.c_void_p(sid), ctypes.byref(value)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return value.value
    finally:
        kernel32.LocalFree(ctypes.cast(value, wintypes.HLOCAL))


def _groups(data: bytes, advapi32: Any, kernel32: Any) -> list[dict[str, Any]]:
    count = wintypes.DWORD.from_buffer_copy(data).value
    offset = TOKEN_GROUPS_HEADER.Groups.offset
    stride = ctypes.sizeof(SID_AND_ATTRIBUTES)
    if count > 4096 or offset + count * stride > len(data):
        raise OSError("GetTokenInformation returned malformed group data.")
    result = []
    for index in range(count):
        item = SID_AND_ATTRIBUTES.from_buffer_copy(data, offset + index * stride)
        attrs = int(item.Attributes)
        result.append({
            "sid": _sid_string(advapi32, kernel32, item.Sid),
            "enabled": bool(attrs & SE_GROUP_ENABLED),
            "deny_only": bool(attrs & SE_GROUP_USE_FOR_DENY_ONLY),
            "attributes": attrs,
        })
    return result


def _privileges(data: bytes, advapi32: Any) -> list[dict[str, Any]]:
    count = wintypes.DWORD.from_buffer_copy(data).value
    offset = TOKEN_PRIVILEGES_HEADER.Privileges.offset
    stride = ctypes.sizeof(LUID_AND_ATTRIBUTES)
    if count > 4096 or offset + count * stride > len(data):
        raise OSError("GetTokenInformation returned malformed privilege data.")
    result = []
    for index in range(count):
        item = LUID_AND_ATTRIBUTES.from_buffer_copy(data, offset + index * stride)
        name_buffer = ctypes.create_unicode_buffer(256)
        name_length = wintypes.DWORD(len(name_buffer))
        if not advapi32.LookupPrivilegeNameW(
            None, ctypes.byref(item.Luid), name_buffer, ctypes.byref(name_length)
        ):
            name = f"LUID:{item.Luid.HighPart}:{item.Luid.LowPart}"
        else:
            name = name_buffer.value
        result.append({
            "name": name,
            "enabled": bool(item.Attributes & 0x00000002),
            "attributes": int(item.Attributes),
        })
    return result


def inspect_current_token() -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("This diagnostic is available only on Windows.")
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    # Declare every pointer-bearing Win32 signature explicitly. ctypes' default
    # c_int conversion can truncate HANDLE/SID pointers on 64-bit Windows.
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        wintypes.LPVOID, ctypes.POINTER(wintypes.LPWSTR)
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    advapi32.LookupPrivilegeNameW.argtypes = [
        wintypes.LPCWSTR, ctypes.POINTER(LUID), wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.LookupPrivilegeNameW.restype = wintypes.BOOL
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)
    ):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        user_data = _token_information(advapi32, token, TOKEN_USER)
        user_sid_ptr = ctypes.c_void_p.from_buffer_copy(user_data).value
        user_sid = _sid_string(advapi32, kernel32, user_sid_ptr)
        groups = _groups(
            _token_information(advapi32, token, TOKEN_GROUPS), advapi32, kernel32
        )
        restricted = _groups(
            _token_information(advapi32, token, TOKEN_RESTRICTED_SIDS),
            advapi32, kernel32,
        )
        integrity_data = _token_information(advapi32, token, TOKEN_INTEGRITY_LEVEL)
        integrity_label = SID_AND_ATTRIBUTES.from_buffer_copy(integrity_data)
        integrity_sid = _sid_string(advapi32, kernel32, integrity_label.Sid)
        privileges = _privileges(
            _token_information(advapi32, token, TOKEN_PRIVILEGES), advapi32
        )
        service_sids = [
            item for item in groups
            if item["sid"].startswith("S-1-5-80-")
        ]
        return {
            "process_id": os.getpid(),
            "user_sid": user_sid,
            "enabled_groups": [item for item in groups if item["enabled"]],
            "deny_only_groups": [item for item in groups if item["deny_only"]],
            "restricted_sids": restricted,
            "integrity_sid": integrity_sid,
            "service_sids": service_sids,
            "frankenstein_service_sid_present": any(
                item["sid"].startswith("S-1-5-80-")
                and item["enabled"] and not item["deny_only"]
                for item in service_sids
            ),
            "privileges": privileges,
            "note": (
                "Service SID presence is token evidence only; it does not prove "
                "the complete broker or harness isolation boundary."
            ),
        }
    finally:
        kernel32.CloseHandle(token)


def main() -> int:
    try:
        print(json.dumps(inspect_current_token(), indent=2, sort_keys=True))
        return 0
    except Exception as exc:
        print(json.dumps({
            "error": type(exc).__name__,
            "message": str(exc),
        }, indent=2))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
