"""Execution-isolated Windows IPC transport for the trusted credential broker.

The server authenticates the connected process token and Job Object membership
before reading request bytes. It then accepts one strict broker-protocol frame
and binds it to the task/attempt fixed by trusted composition.
"""
from __future__ import annotations

import ctypes
import hmac
import os
import re
import struct
import threading
from ctypes import wintypes
from typing import Any
from uuid import UUID

from core.credentials.broker_protocol import (
    BrokerProtocolError,
    BrokerRequest,
    BrokerResponse,
    MAX_REQUEST_FRAME_BYTES,
    MAX_RESPONSE_FRAME_BYTES,
    decode_request,
    decode_response,
    encode_request,
    encode_response,
)

ERROR_PIPE_CONNECTED = 535
ERROR_MORE_DATA = 234
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_OPERATION_ABORTED = 995
ERROR_INVALID_PARAMETER = 87
ERROR_NOT_FOUND = 1168
THREAD_TERMINATE = 0x0001
PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_MESSAGE = 0x00000004
PIPE_READMODE_MESSAGE = 0x00000002
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
OPEN_EXISTING = 3
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TOKEN_USER = 1
TOKEN_IS_APP_CONTAINER = 29
TOKEN_APP_CONTAINER_SID = 31
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

_ENDPOINT_RE = re.compile(r"^[0-9a-f]{32}$")
_SID_RE = re.compile(r"^S-1-(?:[0-9]+-){1,14}[0-9]+$")


class WindowsBrokerIpcError(RuntimeError):
    """Safe Windows broker transport or peer-authentication failure."""


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class WindowsBrokerPipeApi:
    """Native named-pipe and process-token operations; injectable at the server."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Windows broker IPC is available only on Windows.")
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        self._configure()

    def _configure(self) -> None:
        k, a = self.kernel32, self.advapi32
        k.CreateNamedPipeW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
            ctypes.POINTER(_SecurityAttributes),
        ]
        k.CreateNamedPipeW.restype = wintypes.HANDLE
        k.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
        k.ConnectNamedPipe.restype = wintypes.BOOL
        k.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
        k.DisconnectNamedPipe.restype = wintypes.BOOL
        k.FlushFileBuffers.argtypes = [wintypes.HANDLE]
        k.FlushFileBuffers.restype = wintypes.BOOL
        k.ReadFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        k.ReadFile.restype = wintypes.BOOL
        k.WriteFile.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        k.WriteFile.restype = wintypes.BOOL
        k.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        k.CreateFileW.restype = wintypes.HANDLE
        k.SetNamedPipeHandleState.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
            ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(wintypes.DWORD),
        ]
        k.SetNamedPipeHandleState.restype = wintypes.BOOL
        k.WaitNamedPipeW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD]
        k.WaitNamedPipeW.restype = wintypes.BOOL
        k.GetNamedPipeClientProcessId.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG),
        ]
        k.GetNamedPipeClientProcessId.restype = wintypes.BOOL
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.IsProcessInJob.argtypes = [
            wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL),
        ]
        k.IsProcessInJob.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenThread.restype = wintypes.HANDLE
        k.CancelSynchronousIo.argtypes = [wintypes.HANDLE]
        k.CancelSynchronousIo.restype = wintypes.BOOL
        k.LocalFree.argtypes = [ctypes.c_void_p]
        k.LocalFree.restype = ctypes.c_void_p
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        a.OpenProcessToken.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
        ]
        a.OpenProcessToken.restype = wintypes.BOOL
        a.GetTokenInformation.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        a.GetTokenInformation.restype = wintypes.BOOL
        a.ConvertSidToStringSidW.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR),
        ]
        a.ConvertSidToStringSidW.restype = wintypes.BOOL

    @staticmethod
    def _error(operation: str) -> WindowsBrokerIpcError:
        return WindowsBrokerIpcError(
            f"{operation} failed (Windows error {ctypes.get_last_error()})."
        )

    def create_server(
        self, pipe_name: str, user_sid: str, package_sid: str, *,
        inbound_buffer_bytes: int = MAX_REQUEST_FRAME_BYTES + 4,
        outbound_buffer_bytes: int = MAX_RESPONSE_FRAME_BYTES + 4,
    ) -> int:
        for name, value in (
            ("inbound_buffer_bytes", inbound_buffer_bytes),
            ("outbound_buffer_bytes", outbound_buffer_bytes),
        ):
            if type(value) is not int or not 4 <= value <= 1024 * 1024:
                raise WindowsBrokerIpcError(f"{name} is outside the supported buffer range.")
        descriptor = ctypes.c_void_p()
        size = wintypes.DWORD()
        # Both principals are required by the AppContainer named-pipe access
        # check. The package SID is unique to this harness execution.
        sddl = f"D:P(A;;GA;;;{user_sid})(A;;GA;;;{package_sid})S:(ML;;NW;;;LW)"
        if not self.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), ctypes.byref(size),
        ):
            raise self._error("Build broker pipe security descriptor")
        try:
            attributes = _SecurityAttributes(
                ctypes.sizeof(_SecurityAttributes), descriptor, False,
            )
            handle = self.kernel32.CreateNamedPipeW(
                pipe_name,
                PIPE_ACCESS_DUPLEX | FILE_FLAG_FIRST_PIPE_INSTANCE,
                PIPE_TYPE_MESSAGE | PIPE_READMODE_MESSAGE | PIPE_WAIT
                | PIPE_REJECT_REMOTE_CLIENTS,
                1,
                outbound_buffer_bytes,
                inbound_buffer_bytes,
                0,
                ctypes.byref(attributes),
            )
            if handle == INVALID_HANDLE_VALUE:
                raise self._error("CreateNamedPipeW(broker)")
            return int(handle)
        finally:
            self.kernel32.LocalFree(descriptor)

    def connect(self, handle: int) -> None:
        if not self.kernel32.ConnectNamedPipe(handle, None):
            error = ctypes.get_last_error()
            if error != ERROR_PIPE_CONNECTED:
                raise WindowsBrokerIpcError(
                    f"ConnectNamedPipe failed (Windows error {error})."
                )

    def authenticate_client(
        self,
        pipe_handle: int,
        *,
        expected_user_sid: str,
        expected_package_sid: str,
        job_handle: int,
    ) -> int:
        """Authenticate the actual connected process before any request read."""
        pid = wintypes.ULONG()
        if not self.kernel32.GetNamedPipeClientProcessId(
            pipe_handle, ctypes.byref(pid),
        ) or not pid.value:
            raise self._error("GetNamedPipeClientProcessId")
        process = self.kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value,
        )
        if not process:
            raise self._error("OpenProcess(broker client)")
        token = wintypes.HANDLE()
        try:
            if not self.advapi32.OpenProcessToken(
                process, TOKEN_QUERY, ctypes.byref(token),
            ):
                raise self._error("OpenProcessToken(broker client)")
            try:
                is_appcontainer = self._token_dword(token, TOKEN_IS_APP_CONTAINER)
                if is_appcontainer != 1:
                    raise WindowsBrokerIpcError(
                        "Broker client is not an AppContainer process."
                    )
                actual_user = self._token_sid(token, TOKEN_USER)
                actual_package = self._token_sid(token, TOKEN_APP_CONTAINER_SID)
                if not hmac.compare_digest(actual_user.upper(), expected_user_sid.upper()):
                    raise WindowsBrokerIpcError("Broker client user identity mismatch.")
                if not hmac.compare_digest(
                    actual_package.upper(), expected_package_sid.upper(),
                ):
                    raise WindowsBrokerIpcError("Broker client package identity mismatch.")
                in_job = wintypes.BOOL()
                if not self.kernel32.IsProcessInJob(
                    process, job_handle, ctypes.byref(in_job),
                ):
                    raise self._error("IsProcessInJob(broker client)")
                if not in_job.value:
                    raise WindowsBrokerIpcError(
                        "Broker client is outside the execution Job Object."
                    )
                return int(pid.value)
            finally:
                if not self.kernel32.CloseHandle(token):
                    raise self._error("CloseHandle(broker client token)")
        finally:
            if not self.kernel32.CloseHandle(process):
                raise self._error("CloseHandle(broker client process)")

    def _token_buffer(self, token: int, information_class: int):
        needed = wintypes.DWORD()
        self.advapi32.GetTokenInformation(
            token, information_class, None, 0, ctypes.byref(needed),
        )
        if not needed.value:
            raise self._error("GetTokenInformation(size)")
        buffer = ctypes.create_string_buffer(needed.value)
        if not self.advapi32.GetTokenInformation(
            token, information_class, buffer, needed.value, ctypes.byref(needed),
        ):
            raise self._error("GetTokenInformation")
        return buffer

    def _token_dword(self, token: int, information_class: int) -> int:
        buffer = self._token_buffer(token, information_class)
        return int(ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD)).contents.value)

    def _token_sid(self, token: int, information_class: int) -> str:
        buffer = self._token_buffer(token, information_class)
        sid_pointer = ctypes.cast(
            buffer, ctypes.POINTER(ctypes.c_void_p),
        ).contents.value
        if not sid_pointer:
            raise WindowsBrokerIpcError("Windows returned an empty client token SID.")
        sid_text = wintypes.LPWSTR()
        if not self.advapi32.ConvertSidToStringSidW(
            sid_pointer, ctypes.byref(sid_text),
        ):
            raise self._error("ConvertSidToStringSidW")
        try:
            return sid_text.value
        finally:
            self.kernel32.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p))

    def read_request(self, handle: int) -> bytes:
        buffer = ctypes.create_string_buffer(MAX_REQUEST_FRAME_BYTES + 4)
        returned = wintypes.DWORD()
        if not self.kernel32.ReadFile(
            handle, buffer, len(buffer), ctypes.byref(returned), None,
        ):
            error = ctypes.get_last_error()
            if error == ERROR_MORE_DATA:
                raise WindowsBrokerIpcError("Broker request exceeds the frame limit.")
            if error in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                raise WindowsBrokerIpcError("Broker client disconnected before request.")
            raise WindowsBrokerIpcError(f"ReadFile(broker request) failed (Windows error {error}).")
        raw = buffer.raw[:returned.value]
        if len(raw) < 4:
            raise WindowsBrokerIpcError("Broker request frame is truncated.")
        length = struct.unpack("!I", raw[:4])[0]
        if length <= 0 or length > MAX_REQUEST_FRAME_BYTES or length != len(raw) - 4:
            raise WindowsBrokerIpcError("Broker request frame length is invalid.")
        return raw[4:]

    def write_response(self, handle: int, payload: bytes) -> None:
        if not isinstance(payload, bytes) or not payload or len(payload) > MAX_RESPONSE_FRAME_BYTES:
            raise WindowsBrokerIpcError("Broker response is empty or exceeds the frame limit.")
        framed = struct.pack("!I", len(payload)) + payload
        buffer = ctypes.create_string_buffer(framed)
        returned = wintypes.DWORD()
        if not self.kernel32.WriteFile(
            handle, buffer, len(framed), ctypes.byref(returned), None,
        ) or returned.value != len(framed):
            raise self._error("WriteFile(broker response)")

    def flush(self, handle: int) -> None:
        if not self.kernel32.FlushFileBuffers(handle):
            raise self._error("FlushFileBuffers(broker pipe)")

    def disconnect(self, handle: int) -> None:
        if not self.kernel32.DisconnectNamedPipe(handle):
            error = ctypes.get_last_error()
            if error not in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                raise WindowsBrokerIpcError(
                    f"DisconnectNamedPipe failed (Windows error {error})."
                )

    def close(self, handle: int) -> None:
        if handle and not self.kernel32.CloseHandle(handle):
            raise self._error("CloseHandle(broker pipe)")

    def cancel_synchronous_io(self, thread_id: int) -> None:
        thread = self.kernel32.OpenThread(THREAD_TERMINATE, False, thread_id)
        if not thread:
            error = ctypes.get_last_error()
            if error == ERROR_INVALID_PARAMETER:
                return
            raise WindowsBrokerIpcError(
                f"OpenThread(broker server) failed (Windows error {error})."
            )
        try:
            if not self.kernel32.CancelSynchronousIo(thread):
                error = ctypes.get_last_error()
                if error not in (ERROR_NOT_FOUND, ERROR_OPERATION_ABORTED):
                    raise WindowsBrokerIpcError(
                        f"CancelSynchronousIo(broker server) failed (Windows error {error})."
                    )
        finally:
            self.kernel32.CloseHandle(thread)

    def connect_client(self, pipe_name: str, timeout_ms: int = 5000) -> int:
        if not self.kernel32.WaitNamedPipeW(pipe_name, timeout_ms):
            raise self._error("WaitNamedPipeW(broker)")
        handle = self.kernel32.CreateFileW(
            pipe_name, GENERIC_READ | GENERIC_WRITE, 0, None,
            OPEN_EXISTING, 0, None,
        )
        if handle == INVALID_HANDLE_VALUE:
            raise self._error("CreateFileW(broker client)")
        mode = wintypes.DWORD(PIPE_READMODE_MESSAGE)
        if not self.kernel32.SetNamedPipeHandleState(
            handle, ctypes.byref(mode), None, None,
        ):
            error = ctypes.get_last_error()
            self.kernel32.CloseHandle(handle)
            raise WindowsBrokerIpcError(
                f"SetNamedPipeHandleState failed (Windows error {error})."
            )
        return int(handle)

    def write_request(self, handle: int, payload: bytes) -> None:
        if not isinstance(payload, bytes) or not payload or len(payload) > MAX_REQUEST_FRAME_BYTES:
            raise WindowsBrokerIpcError("Broker request is empty or exceeds the frame limit.")
        framed = struct.pack("!I", len(payload)) + payload
        buffer = ctypes.create_string_buffer(framed)
        returned = wintypes.DWORD()
        if not self.kernel32.WriteFile(
            handle, buffer, len(framed), ctypes.byref(returned), None,
        ) or returned.value != len(framed):
            raise self._error("WriteFile(broker request)")

    def read_response(self, handle: int) -> bytes:
        buffer = ctypes.create_string_buffer(MAX_RESPONSE_FRAME_BYTES + 4)
        returned = wintypes.DWORD()
        if not self.kernel32.ReadFile(
            handle, buffer, len(buffer), ctypes.byref(returned), None,
        ):
            error = ctypes.get_last_error()
            if error == ERROR_MORE_DATA:
                raise WindowsBrokerIpcError("Broker response exceeds the frame limit.")
            if error in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                raise WindowsBrokerIpcError("Broker disconnected before its response.")
            raise WindowsBrokerIpcError(f"ReadFile(broker response) failed (Windows error {error}).")
        raw = buffer.raw[:returned.value]
        if len(raw) < 4:
            raise WindowsBrokerIpcError("Broker response frame is truncated.")
        length = struct.unpack("!I", raw[:4])[0]
        if length <= 0 or length > MAX_RESPONSE_FRAME_BYTES or length != len(raw) - 4:
            raise WindowsBrokerIpcError("Broker response frame length is invalid.")
        return raw[4:]


class WindowsBrokerPipeServer:
    """Single-request endpoint bound to one AppContainer, Job, task and attempt."""

    def __init__(
        self,
        *,
        endpoint_id: str,
        user_sid: str,
        package_sid: str,
        job_handle: int,
        task_id: str,
        attempt_id: str,
        invocation_service: Any,
        api: Any | None = None,
    ) -> None:
        try:
            UUID(hex=endpoint_id)
        except (TypeError, ValueError, AttributeError):
            raise WindowsBrokerIpcError("endpoint_id must be a UUID hex string.") from None
        if not isinstance(endpoint_id, str) or not _ENDPOINT_RE.fullmatch(endpoint_id):
            raise WindowsBrokerIpcError("endpoint_id must be lowercase UUID hex.")
        if not isinstance(user_sid, str) or not _SID_RE.fullmatch(user_sid):
            raise WindowsBrokerIpcError("user_sid is invalid.")
        if not isinstance(package_sid, str) or not _SID_RE.fullmatch(package_sid):
            raise WindowsBrokerIpcError("package_sid is invalid.")
        if type(job_handle) is not int or job_handle <= 0:
            raise WindowsBrokerIpcError("A live worker-owned Job Object handle is required.")
        for name, value in (("task_id", task_id), ("attempt_id", attempt_id)):
            if (
                not isinstance(value, str) or not value.strip()
                or len(value) > 256 or any(ord(ch) < 32 for ch in value)
            ):
                raise WindowsBrokerIpcError(f"{name} is invalid.")
        if not callable(getattr(invocation_service, "invoke", None)):
            raise WindowsBrokerIpcError("A trusted broker invocation service is required.")
        self.endpoint_id = endpoint_id
        self.user_sid = user_sid
        self.package_sid = package_sid
        self.job_handle = job_handle
        self.task_id = task_id
        self.attempt_id = attempt_id
        self._invocation_service = invocation_service
        self._api = api
        self.pipe_name = rf"\\.\pipe\frankenstein-broker-{endpoint_id}"
        self.authenticated_client_pid: int | None = None
        self._served = False
        self._server_thread_id: int | None = None
        self._active = False
        self._cancel_requested = False

    def cancel(self) -> None:
        """Cancel a blocked synchronous connect/read/write on the serving thread."""
        thread_id = self._server_thread_id
        if not self._active or thread_id is None:
            return
        self._cancel_requested = True
        api = self._api
        if api is None:
            return
        cancel = getattr(api, "cancel_synchronous_io", None)
        if not callable(cancel):
            raise WindowsBrokerIpcError("Broker API cannot cancel blocked synchronous I/O.")
        cancel(thread_id)

    def serve_once(self, *, on_listening=None) -> BrokerResponse:
        if self._served:
            raise WindowsBrokerIpcError("This execution-scoped broker endpoint is already consumed.")
        self._served = True
        api = self._api or WindowsBrokerPipeApi()
        self._api = api
        handle = api.create_server(self.pipe_name, self.user_sid, self.package_sid)
        connected = False
        self._server_thread_id = threading.get_native_id()
        self._active = True
        try:
            if on_listening is not None:
                on_listening()
            api.connect(handle)
            connected = True
            # Authenticate the actual process token and Job membership before
            # reading or parsing any model-controlled request bytes.
            pid = api.authenticate_client(
                handle,
                expected_user_sid=self.user_sid,
                expected_package_sid=self.package_sid,
                job_handle=self.job_handle,
            )
            if type(pid) is not int or pid <= 0:
                raise WindowsBrokerIpcError("Authenticated broker client PID is invalid.")
            self.authenticated_client_pid = pid
            request = decode_request(api.read_request(handle))
            response = self._invocation_service.invoke(
                request, task_id=self.task_id, attempt_id=self.attempt_id,
            )
            if not isinstance(response, BrokerResponse):
                raise WindowsBrokerIpcError("Trusted broker returned an invalid response.")
            if not hmac.compare_digest(response.request_id, request.request_id):
                raise WindowsBrokerIpcError("Trusted broker response request ID does not match.")
            api.write_response(handle, encode_response(response))
            api.flush(handle)
            return response
        except BrokerProtocolError:
            raise WindowsBrokerIpcError("Broker request protocol validation failed.") from None
        except WindowsBrokerIpcError:
            if not self._cancel_requested:
                raise
        finally:
            try:
                if connected:
                    api.disconnect(handle)
            finally:
                try:
                    api.close(handle)
                finally:
                    self._active = False
                    self._server_thread_id = None


class WindowsBrokerPipeClient:
    """One-request client for a harness-side broker tool bridge."""

    def __init__(self, pipe_name: str, *, api: Any | None = None) -> None:
        prefix = r"\\.\pipe\frankenstein-broker-"
        if (
            not isinstance(pipe_name, str)
            or not pipe_name.startswith(prefix)
            or not _ENDPOINT_RE.fullmatch(pipe_name[len(prefix):])
        ):
            raise WindowsBrokerIpcError("Pipe name is outside the broker namespace.")
        self.pipe_name = pipe_name
        self._api = api

    def request(self, request: BrokerRequest) -> BrokerResponse:
        if not isinstance(request, BrokerRequest):
            raise TypeError("request must be a validated BrokerRequest.")
        api = self._api or WindowsBrokerPipeApi()
        handle = api.connect_client(self.pipe_name)
        try:
            api.write_request(handle, encode_request(request))
            response = decode_response(api.read_response(handle))
            if not hmac.compare_digest(response.request_id, request.request_id):
                raise WindowsBrokerIpcError("Broker response request ID does not match.")
            return response
        except BrokerProtocolError:
            raise WindowsBrokerIpcError("Broker response protocol validation failed.") from None
        finally:
            api.close(handle)
