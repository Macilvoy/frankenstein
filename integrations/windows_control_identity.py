"""Windows process-token identity adapter for the local Control API.

This adapter identifies the Windows security principal attached to the current
process. It does not prove interactive user presence or re-authenticate a
person; callers must combine it with an explicit command policy.
"""
from __future__ import annotations

import ctypes
from dataclasses import dataclass
import os
from datetime import datetime, timedelta, timezone
from typing import Callable, ClassVar

from core.policies.authorization import AuthenticatedPrincipal


_TOKEN_QUERY = 0x0008
_TOKEN_USER = 1
_ERROR_INSUFFICIENT_BUFFER = 122


class _SidAndAttributes(ctypes.Structure):
    _fields_ = [("sid", ctypes.c_void_p), ("attributes", ctypes.c_uint32)]


class _TokenUser(ctypes.Structure):
    _fields_ = [("user", _SidAndAttributes)]


def _is_valid_sid_text(value: object) -> bool:
    """Validate canonical Windows SID structure and numeric component bounds."""
    if not isinstance(value, str) or len(value) > 184:
        return False
    parts = value.split("-")
    # A TokenUser account SID must include at least one subauthority (the
    # account/identifier RID); an authority-only SID is not a user identity.
    if len(parts) < 4 or len(parts) > 18 or parts[:2] != ["S", "1"]:
        return False
    numbers = parts[2:]
    if any(not part or not part.isascii() or not part.isdecimal() for part in numbers):
        return False
    if any(len(part) > 1 and part.startswith("0") for part in numbers):
        return False
    authority = int(numbers[0])
    subauthorities = tuple(int(part) for part in numbers[1:])
    return authority <= (2**48 - 1) and all(
        item <= (2**32 - 1) for item in subauthorities
    )


def _resolve_current_process_user_sid() -> str:
    """Read TokenUser from the current process access token using Win32 APIs."""
    if os.name != "nt":
        raise OSError("Windows process-token identity is available only on Windows.")

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    advapi32.OpenProcessToken.argtypes = (
        ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
    )
    advapi32.OpenProcessToken.restype = ctypes.c_int
    advapi32.GetTokenInformation.argtypes = (
        ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.POINTER(ctypes.c_uint32),
    )
    advapi32.GetTokenInformation.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_int
    advapi32.ConvertSidToStringSidW.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(ctypes.c_wchar_p),
    )
    advapi32.ConvertSidToStringSidW.restype = ctypes.c_int
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p

    token = ctypes.c_void_p()
    opened = bool(advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token),
    ))
    if not opened:
        error = ctypes.get_last_error()
        # A failing native call should not normally return a handle, but do
        # not leak one if an implementation or test double partially sets it.
        if token.value:
            try:
                kernel32.CloseHandle(token)
            except Exception:
                pass
        raise OSError(error, "Could not open the current process token.")
    if not token.value:
        raise OSError(ctypes.get_last_error(), "Could not open the current process token.")

    try:
        required = ctypes.c_uint32()
        sized = bool(advapi32.GetTokenInformation(
            token, _TOKEN_USER, None, 0, ctypes.byref(required),
        ))
        error = ctypes.get_last_error()
        if sized or required.value <= 0 or error != _ERROR_INSUFFICIENT_BUFFER:
            raise OSError(error, "Could not size the Windows TokenUser record.")
        buffer = ctypes.create_string_buffer(required.value)
        if not advapi32.GetTokenInformation(
            token, _TOKEN_USER, buffer, required.value, ctypes.byref(required),
        ):
            raise OSError(ctypes.get_last_error(), "Could not read the Windows TokenUser record.")
        token_user = ctypes.cast(buffer, ctypes.POINTER(_TokenUser)).contents
        sid_text = ctypes.c_wchar_p()
        if not advapi32.ConvertSidToStringSidW(token_user.user.sid, ctypes.byref(sid_text)):
            raise OSError(ctypes.get_last_error(), "Could not convert the Windows user SID.")
        try:
            sid = sid_text.value
        finally:
            if kernel32.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p)):
                raise OSError("Could not release the converted Windows SID string.")
        if not _is_valid_sid_text(sid):
            raise OSError("The current process token returned an invalid user SID.")
    except BaseException:
        # Preserve the original failure while still attempting token cleanup.
        try:
            kernel32.CloseHandle(token)
        except Exception:
            pass
        raise
    if not kernel32.CloseHandle(token):
        raise OSError(ctypes.get_last_error(), "Could not close the Windows process token.")
    return sid


@dataclass(frozen=True, slots=True, init=False)
class WindowsProcessTokenPrincipalProvider:
    """Mint a short-lived principal from the current process's Windows user SID."""

    issuer: ClassVar[str] = "windows-local-process-token"
    provider_id: ClassVar[str] = "windows-process-token"

    _sid_resolver: Callable[[], str]
    _assertion_lifetime: timedelta

    def __init__(
        self,
        *,
        sid_resolver: Callable[[], str] | None = None,
        assertion_lifetime: timedelta = timedelta(seconds=60),
    ) -> None:
        if (
            not isinstance(assertion_lifetime, timedelta)
            or assertion_lifetime <= timedelta(0)
            or assertion_lifetime > timedelta(minutes=5)
        ):
            raise ValueError("assertion_lifetime must be positive and no longer than five minutes.")
        if sid_resolver is not None and not callable(sid_resolver):
            raise TypeError("sid_resolver must be callable.")
        object.__setattr__(
            self, "_sid_resolver",
            _resolve_current_process_user_sid if sid_resolver is None else sid_resolver,
        )
        object.__setattr__(self, "_assertion_lifetime", assertion_lifetime)

    def resolve_current_principal(self) -> AuthenticatedPrincipal:
        sid = self._sid_resolver()
        if not isinstance(sid, str) or not _is_valid_sid_text(sid):
            raise ValueError("The Windows process-token provider returned an invalid user SID.")
        now = datetime.now(timezone.utc)
        return AuthenticatedPrincipal(
            issuer=self.issuer,
            subject=f"sid:{sid}",
            provider_id=self.provider_id,
            authenticated_at=now,
            expires_at=now + self._assertion_lifetime,
            authentication_method="windows-process-access-token",
            assurance_level="local-process-token",
        )
