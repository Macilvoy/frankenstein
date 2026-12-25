"""Authenticated, bounded same-user named-pipe transport for Windows supervision.

The transport is intentionally execution-scoped: each connection accepts one
request for one execution, while the service can recreate the same endpoint
across worker reconnects. Every request validates the connecting process
token and execution-scoped reconnect capability before dispatch. It exposes
no process-launch or PID-control operation.
"""
from __future__ import annotations

import base64
import ctypes
import hmac
import os
import re
import struct
import threading
from ctypes import wintypes
from typing import Any, Callable

from integrations.windows_process_supervision import (
    MAX_IPC_MESSAGE_BYTES,
    SupervisorRequest,
)

ERROR_PIPE_CONNECTED = 535
ERROR_MORE_DATA = 234
ERROR_BROKEN_PIPE = 109
ERROR_NO_DATA = 232
ERROR_PIPE_NOT_CONNECTED = 233
PIPE_ACCESS_DUPLEX = 0x00000003
FILE_FLAG_FIRST_PIPE_INSTANCE = 0x00080000
PIPE_TYPE_MESSAGE = 0x00000004
PIPE_READMODE_MESSAGE = 0x00000002
PIPE_WAIT = 0x00000000
PIPE_REJECT_REMOTE_CLIENTS = 0x00000008
OPEN_EXISTING = 3
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
TOKEN_QUERY = 0x0008
TOKEN_USER = 1
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
_ENDPOINT_RE = re.compile(r"^[0-9a-f]{32}$")
_SID_RE = re.compile(r"^S-1-(?:[0-9]+-){1,14}[0-9]+$")


class SupervisorIpcError(RuntimeError):
    """A named-pipe operation or peer authentication failed."""


class SupervisorClientDisconnected(SupervisorIpcError):
    """A peer disconnected before its request was authenticated and dispatched."""


class _SecurityAttributes(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


class WindowsNamedPipeApi:
    """Small ctypes wrapper; injectable API objects keep protocol tests portable."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Windows named-pipe IPC is available only on Windows.")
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
        k.GetCurrentThread.argtypes = []
        k.GetCurrentThread.restype = wintypes.HANDLE
        k.GetNamedPipeClientProcessId.argtypes = [
            wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG),
        ]
        k.GetNamedPipeClientProcessId.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        k.LocalFree.argtypes = [ctypes.c_void_p]
        k.LocalFree.restype = ctypes.c_void_p
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(wintypes.DWORD),
        ]
        a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
        a.ImpersonateNamedPipeClient.argtypes = [wintypes.HANDLE]
        a.ImpersonateNamedPipeClient.restype = wintypes.BOOL
        a.RevertToSelf.argtypes = []
        a.RevertToSelf.restype = wintypes.BOOL
        a.OpenThreadToken.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL,
            ctypes.POINTER(wintypes.HANDLE),
        ]
        a.OpenThreadToken.restype = wintypes.BOOL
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
    def _error(operation: str) -> SupervisorIpcError:
        return SupervisorIpcError(f"{operation} failed (Windows error {ctypes.get_last_error()}).")

    def create_server(self, pipe_name: str, user_sid: str) -> int:
        descriptor = ctypes.c_void_p()
        size = wintypes.DWORD()
        sddl = f"D:P(A;;GA;;;{user_sid})S:(ML;;NW;;;ME)"
        if not self.advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
            sddl, 1, ctypes.byref(descriptor), ctypes.byref(size),
        ):
            raise self._error("Build named-pipe security descriptor")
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
                MAX_IPC_MESSAGE_BYTES + 4,
                MAX_IPC_MESSAGE_BYTES + 4,
                0,
                ctypes.byref(attributes),
            )
            if handle == INVALID_HANDLE_VALUE:
                raise self._error("CreateNamedPipeW")
            return int(handle)
        finally:
            self.kernel32.LocalFree(descriptor)

    def connect(self, handle: int) -> None:
        if not self.kernel32.ConnectNamedPipe(handle, None):
            error = ctypes.get_last_error()
            if error != ERROR_PIPE_CONNECTED:
                raise SupervisorIpcError(f"ConnectNamedPipe failed (Windows error {error}).")

    def flush(self, handle: int) -> None:
        """Wait until the client has consumed all response bytes before disconnect."""
        if not self.kernel32.FlushFileBuffers(handle):
            raise self._error("FlushFileBuffers(named pipe)")

    def disconnect(self, handle: int) -> None:
        if not self.kernel32.DisconnectNamedPipe(handle):
            error = ctypes.get_last_error()
            if error not in (ERROR_BROKEN_PIPE, ERROR_NO_DATA, ERROR_PIPE_NOT_CONNECTED):
                raise SupervisorIpcError(f"DisconnectNamedPipe failed (Windows error {error}).")

    def connect_client(self, pipe_name: str, timeout_ms: int = 5000) -> int:
        if not self.kernel32.WaitNamedPipeW(pipe_name, timeout_ms):
            raise self._error("WaitNamedPipeW")
        handle = self.kernel32.CreateFileW(
            pipe_name, GENERIC_READ | GENERIC_WRITE, 0, None,
            OPEN_EXISTING, 0, None,
        )
        if handle == INVALID_HANDLE_VALUE:
            raise self._error("CreateFileW(named pipe client)")
        mode = wintypes.DWORD(PIPE_READMODE_MESSAGE)
        if not self.kernel32.SetNamedPipeHandleState(
            handle, ctypes.byref(mode), None, None,
        ):
            error = ctypes.get_last_error()
            self.kernel32.CloseHandle(handle)
            raise SupervisorIpcError(f"SetNamedPipeHandleState failed (Windows error {error}).")
        return int(handle)

    def client_identity(self, pipe_handle: int) -> tuple[int, str]:
        """Read PID from the pipe and SID from its impersonated client token."""
        pid = wintypes.ULONG()
        if not self.kernel32.GetNamedPipeClientProcessId(pipe_handle, ctypes.byref(pid)):
            raise self._error("GetNamedPipeClientProcessId")
        if not self.advapi32.ImpersonateNamedPipeClient(pipe_handle):
            raise self._error("ImpersonateNamedPipeClient")
        token = wintypes.HANDLE()
        try:
            thread = self.kernel32.GetCurrentThread()
            if not self.advapi32.OpenThreadToken(
                thread, TOKEN_QUERY, True, ctypes.byref(token),
            ):
                raise self._error("OpenThreadToken(pipe client)")
            try:
                needed = wintypes.DWORD()
                self.advapi32.GetTokenInformation(
                    token, TOKEN_USER, None, 0, ctypes.byref(needed),
                )
                if not needed.value:
                    raise self._error("GetTokenInformation(TokenUser size)")
                buffer = ctypes.create_string_buffer(needed.value)
                if not self.advapi32.GetTokenInformation(
                    token, TOKEN_USER, buffer, needed.value, ctypes.byref(needed),
                ):
                    raise self._error("GetTokenInformation(TokenUser)")
                sid_pointer = ctypes.cast(
                    buffer, ctypes.POINTER(ctypes.c_void_p),
                ).contents.value
                sid_text = wintypes.LPWSTR()
                if not self.advapi32.ConvertSidToStringSidW(
                    sid_pointer, ctypes.byref(sid_text),
                ):
                    raise self._error("ConvertSidToStringSidW")
                try:
                    return int(pid.value), sid_text.value
                finally:
                    self.kernel32.LocalFree(ctypes.cast(sid_text, ctypes.c_void_p))
            finally:
                self.kernel32.CloseHandle(token)
        finally:
            if not self.advapi32.RevertToSelf():
                raise self._error("RevertToSelf")

    def read_message(self, handle: int) -> bytes:
        buffer = ctypes.create_string_buffer(MAX_IPC_MESSAGE_BYTES + 4)
        returned = wintypes.DWORD()
        if not self.kernel32.ReadFile(
            handle, buffer, len(buffer), ctypes.byref(returned), None,
        ):
            error = ctypes.get_last_error()
            if error == ERROR_MORE_DATA:
                raise SupervisorIpcError("Named-pipe request exceeds the message limit.")
            if error in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                raise SupervisorClientDisconnected("Named-pipe client disconnected before request dispatch.")
            raise SupervisorIpcError(f"ReadFile failed (Windows error {error}).")
        raw = buffer.raw[:returned.value]
        if len(raw) < 4:
            raise SupervisorIpcError("Named-pipe frame is truncated.")
        length = struct.unpack("!I", raw[:4])[0]
        if length <= 0 or length > MAX_IPC_MESSAGE_BYTES or length != len(raw) - 4:
            raise SupervisorIpcError("Named-pipe frame length is invalid.")
        return raw[4:]

    def write_message(self, handle: int, payload: bytes) -> None:
        if not isinstance(payload, bytes) or not payload or len(payload) > MAX_IPC_MESSAGE_BYTES:
            raise SupervisorIpcError("Named-pipe response is empty or exceeds the message limit.")
        framed = struct.pack("!I", len(payload)) + payload
        buffer = ctypes.create_string_buffer(framed)
        returned = wintypes.DWORD()
        if not self.kernel32.WriteFile(
            handle, buffer, len(framed), ctypes.byref(returned), None,
        ) or returned.value != len(framed):
            raise self._error("WriteFile")

    def close(self, handle: int) -> None:
        if handle and not self.kernel32.CloseHandle(handle):
            raise self._error("CloseHandle")


class WindowsSupervisorPipeServer:
    """One-connection endpoint bound to one execution and one capability."""

    def __init__(
        self,
        *,
        endpoint_id: str,
        user_sid: str,
        execution_id: str,
        capability: bytes,
        api: Any | None = None,
    ) -> None:
        if not isinstance(endpoint_id, str) or not _ENDPOINT_RE.fullmatch(endpoint_id):
            raise SupervisorIpcError("endpoint_id must be a lowercase UUID hex string.")
        if not isinstance(user_sid, str) or not _SID_RE.fullmatch(user_sid):
            raise SupervisorIpcError("user_sid is invalid.")
        if not isinstance(execution_id, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}", execution_id,
        ):
            raise SupervisorIpcError("execution_id is invalid.")
        if not isinstance(capability, bytes) or len(capability) != 32:
            raise SupervisorIpcError("capability must contain exactly 256 bits.")
        self.endpoint_id = endpoint_id
        self.user_sid = user_sid
        self.execution_id = execution_id
        self._capability = base64.urlsafe_b64encode(capability).rstrip(b"=").decode("ascii")
        self.pipe_name = rf"\\.\pipe\frankenstein-supervisor-{endpoint_id}"
        self._api = api
        self.authenticated_client_pid: int | None = None
        self._served = False

    def serve_once(
        self,
        handler: Callable[[SupervisorRequest], bytes],
        *,
        on_listening: Callable[[], None] | None = None,
    ) -> None:
        if self._served:
            raise SupervisorIpcError("This execution-scoped pipe endpoint is already consumed.")
        self._served = True
        api = self._api or WindowsNamedPipeApi()
        handle = api.create_server(self.pipe_name, self.user_sid)
        if on_listening is not None:
            on_listening()
        connected = False
        try:
            api.connect(handle)
            connected = True
            # Windows associates the impersonation context with the last
            # message read from the pipe. Read one strictly bounded frame
            # before impersonating; do not parse or dispatch it until peer
            # identity has been authenticated.
            raw_request = api.read_message(handle)
            client_pid, client_sid = api.client_identity(handle)
            if type(client_pid) is not int or client_pid <= 0:
                raise SupervisorIpcError("Named-pipe client PID is invalid.")
            if (
                not isinstance(client_sid, str)
                or not hmac.compare_digest(client_sid.upper(), self.user_sid.upper())
            ):
                raise SupervisorIpcError("Named-pipe client token belongs to another user.")
            self.authenticated_client_pid = client_pid
            request = SupervisorRequest.from_json(raw_request)
            if not hmac.compare_digest(request.execution_id, self.execution_id):
                raise SupervisorIpcError("Request targets a different execution.")
            if not hmac.compare_digest(request.capability, self._capability):
                raise SupervisorIpcError("Reconnect capability is invalid.")
            response = handler(request)
            api.write_message(handle, response)
            # A successful WriteFile only queues the message. Disconnecting
            # immediately can discard it before the client reads, yielding
            # ERROR_PIPE_NOT_CONNECTED (233). Drain it while the client is
            # waiting in ReadFile, then close the execution-scoped endpoint.
            flush = getattr(api, "flush", None)
            if flush is not None:
                flush(handle)
        finally:
            try:
                if connected:
                    disconnect = getattr(api, "disconnect", None)
                    if disconnect is not None:
                        disconnect(handle)
            finally:
                api.close(handle)



class WindowsSupervisorPipeClient:
    """Synchronous one-request client for an execution-scoped supervisor pipe."""

    def __init__(self, pipe_name: str, *, api: Any | None = None) -> None:
        prefix = r"\\.\pipe\frankenstein-supervisor-"
        if (
            not isinstance(pipe_name, str)
            or not pipe_name.startswith(prefix)
            or not _ENDPOINT_RE.fullmatch(pipe_name[len(prefix):])
        ):
            raise SupervisorIpcError("Pipe name is outside the Frankenstein supervisor namespace.")
        self.pipe_name = pipe_name
        self._api = api

    def request(self, request: SupervisorRequest) -> bytes:
        if not isinstance(request, SupervisorRequest):
            raise TypeError("request must be a SupervisorRequest")
        api = self._api or WindowsNamedPipeApi()
        handle = api.connect_client(self.pipe_name)
        try:
            api.write_message(handle, request.to_json())
            return api.read_message(handle)
        finally:
            api.close(handle)


class WindowsSupervisorPipeService:
    """Keep one execution-scoped pipe endpoint available across worker reconnects.

    Each request uses a fresh one-connection pipe instance with the same
    execution endpoint and capability. The service remains alive until the
    authenticated handler records terminal acknowledgement. It intentionally
    has no idle timeout: a disconnected worker must be able to reconnect.
    """

    def __init__(
        self,
        *,
        endpoint_id: str,
        user_sid: str,
        execution_id: str,
        capability: bytes,
        api_factory: Callable[[], Any] | None = None,
    ) -> None:
        # Reuse the server constructor's strict validation before entering the
        # serving loop. No pipe is created by this validation instance.
        WindowsSupervisorPipeServer(
            endpoint_id=endpoint_id,
            user_sid=user_sid,
            execution_id=execution_id,
            capability=capability,
            api=object(),
        )
        self.endpoint_id = endpoint_id
        self.user_sid = user_sid
        self.execution_id = execution_id
        self.capability = capability
        self._api_factory = api_factory
        self.ready_event = threading.Event()

    def serve(
        self,
        handler: Callable[[SupervisorRequest], bytes],
        *,
        terminal_acknowledged: Callable[[], bool],
    ) -> int:
        """Serve authenticated requests until durable terminal acknowledgement.

        The callback must become true only after the caller has durably
        committed the terminal task/attempt/result state. A pipe disconnect
        or malformed request raises and stops the service; callers must then
        quarantine the execution rather than infer completion.
        """
        if not callable(handler) or not callable(terminal_acknowledged):
            raise TypeError("handler and terminal_acknowledged must be callable")
        served = 0
        while not terminal_acknowledged():
            api = self._api_factory() if self._api_factory is not None else None
            endpoint = WindowsSupervisorPipeServer(
                endpoint_id=self.endpoint_id,
                user_sid=self.user_sid,
                execution_id=self.execution_id,
                capability=self.capability,
                api=api,
            )
            try:
                endpoint.serve_once(handler, on_listening=self.ready_event.set)
            except SupervisorClientDisconnected:
                # No complete request was received or dispatched. Preserve the
                # live child and wait for a fresh authenticated connection.
                continue
            served += 1
        return served
