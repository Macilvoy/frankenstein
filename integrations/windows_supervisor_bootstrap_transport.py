"""One-shot bounded inherited-pipe transport for detached supervisor bootstrap.

The parent end sends the ephemeral request and receives a nonce-bound ready
acknowledgement. The supervisor end receives the request and sends readiness.
Process creation and its restricted inherited-handle allow-list are deliberately
owned by the launcher layer; this module never places payloads in argv or disk.
"""
from __future__ import annotations

import ctypes
import json
import os
import struct
import threading
from typing import Any

from integrations.windows_supervisor_bootstrap import (
    MAX_BOOTSTRAP_BYTES,
    SupervisorBootstrapError,
    SupervisorBootstrapReady,
    SupervisorBootstrapRequest,
)

_FRAME = struct.Struct("!I")
_MAX_READY_BYTES = 4096
_MAX_STARTUP_DIAGNOSTIC_BYTES = 2048


class SupervisorBootstrapTransportError(RuntimeError):
    """The one-shot bootstrap channel could not complete safely."""


class WindowsSupervisorBootstrapChannel:
    """One endpoint of a pair of anonymous byte pipes."""

    def __init__(self, *, read_handle: int, write_handle: int, role: str, api: Any) -> None:
        if type(read_handle) is not int or read_handle <= 0:
            raise ValueError("read_handle must be a valid native handle")
        if type(write_handle) is not int or write_handle <= 0:
            raise ValueError("write_handle must be a valid native handle")
        if role not in {"parent", "supervisor"}:
            raise ValueError("role must be parent or supervisor")
        if api is None:
            raise TypeError("a bootstrap pipe API is required")
        self._role = role
        self._read_handle = read_handle
        self._write_handle = write_handle
        self._api = api
        self._lock = threading.Lock()
        self._closed = False
        self._sent = False
        self._received = False

    @classmethod
    def create_pair(cls, *, api: Any | None = None) -> tuple[
        "WindowsSupervisorBootstrapChannel", "WindowsSupervisorBootstrapChannel"
    ]:
        """Create parent and supervisor endpoints; only child handles inherit."""
        native = api or _WindowsBootstrapPipeApi()
        request_read, request_write, ready_read, ready_write = native.create_pair()
        try:
            parent = cls(read_handle=ready_read, write_handle=request_write, role="parent", api=native)
            child = cls(read_handle=request_read, write_handle=ready_write, role="supervisor", api=native)
            return parent, child
        except BaseException:
            for handle in (request_read, request_write, ready_read, ready_write):
                try:
                    native.close(handle)
                except Exception:
                    pass
            raise

    @property
    def inherited_handles(self) -> tuple[int, int]:
        """The exact (read, write) handles to place in CreateProcess handle-list."""
        with self._lock:
            self._ensure_open()
            return self._read_handle, self._write_handle

    def _ensure_open(self) -> None:
        if self._closed:
            raise SupervisorBootstrapTransportError("Bootstrap channel is closed.")

    def _write_frame(self, payload: bytes, *, maximum: int) -> None:
        if not isinstance(payload, bytes) or not payload or len(payload) > maximum:
            raise SupervisorBootstrapTransportError("Bootstrap frame is empty or oversized.")
        frame = _FRAME.pack(len(payload)) + payload
        offset = 0
        while offset < len(frame):
            written = self._api.write(self._write_handle, frame[offset:])
            if type(written) is not int or written <= 0 or written > len(frame) - offset:
                raise SupervisorBootstrapTransportError("Bootstrap pipe write made invalid progress.")
            offset += written

    def _read_frame(self, *, maximum: int) -> bytes:
        header = self._read_exact(_FRAME.size)
        (length,) = _FRAME.unpack(header)
        if length < 1 or length > maximum:
            raise SupervisorBootstrapTransportError("Bootstrap frame length is outside its limit.")
        return self._read_exact(length)

    def _read_exact(self, length: int) -> bytes:
        chunks: list[bytes] = []
        remaining = length
        while remaining:
            chunk = self._api.read(self._read_handle, remaining)
            if not isinstance(chunk, bytes) or not chunk or len(chunk) > remaining:
                raise SupervisorBootstrapTransportError("Bootstrap pipe closed before the frame completed.")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def send_request(self, request: SupervisorBootstrapRequest) -> None:
        if self._role != "parent":
            raise SupervisorBootstrapTransportError("Only the parent endpoint may send a bootstrap request.")
        if not isinstance(request, SupervisorBootstrapRequest):
            raise TypeError("request must be a SupervisorBootstrapRequest")
        with self._lock:
            self._ensure_open()
            if self._sent:
                raise SupervisorBootstrapTransportError("Bootstrap request can be sent only once.")
            self._sent = True
            self._write_frame(request.to_json(), maximum=MAX_BOOTSTRAP_BYTES)

    def receive_request(self) -> SupervisorBootstrapRequest:
        if self._role != "supervisor":
            raise SupervisorBootstrapTransportError("Only the supervisor endpoint may receive a bootstrap request.")
        with self._lock:
            self._ensure_open()
            if self._received:
                raise SupervisorBootstrapTransportError("Bootstrap request can be received only once.")
            self._received = True
            raw = self._read_frame(maximum=MAX_BOOTSTRAP_BYTES)
            request = SupervisorBootstrapRequest.from_json(raw)
            return request

    def send_startup_error(self, error_type: str, detail: str) -> None:
        """Send a bounded, sanitized failure that occurred before request consumption."""
        if self._role != "supervisor":
            raise SupervisorBootstrapTransportError(
                "Only the supervisor endpoint may send a startup diagnostic."
            )
        if (not isinstance(error_type, str) or not error_type
                or not isinstance(detail, str) or not detail):
            raise ValueError("startup diagnostic fields must be non-empty strings")
        payload = json.dumps(
            {"kind": "startup_error", "error_type": error_type[:80], "detail": detail[:240]},
            ensure_ascii=True, separators=(",", ":"), sort_keys=True,
        ).encode("utf-8")
        with self._lock:
            self._ensure_open()
            if self._sent:
                raise SupervisorBootstrapTransportError("Bootstrap response can be sent only once.")
            self._sent = True
            self._write_frame(payload, maximum=_MAX_STARTUP_DIAGNOSTIC_BYTES)

    def receive_startup_error(self) -> str | None:
        """Read a child startup diagnostic after the request pipe has failed."""
        if self._role != "parent":
            raise SupervisorBootstrapTransportError(
                "Only the parent endpoint may receive a startup diagnostic."
            )
        with self._lock:
            self._ensure_open()
            if self._received:
                raise SupervisorBootstrapTransportError("Bootstrap response can be received only once.")
            self._received = True
            raw = self._read_frame(maximum=_MAX_STARTUP_DIAGNOSTIC_BYTES)
        try:
            value = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None
        if (not isinstance(value, dict)
                or set(value) != {"kind", "error_type", "detail"}
                or value.get("kind") != "startup_error"
                or not isinstance(value.get("error_type"), str)
                or not isinstance(value.get("detail"), str)):
            return None
        error_type = value["error_type"][:80]
        detail = value["detail"][:240].replace("\r", " ").replace("\n", " ")
        return f"{error_type}: {detail}"

    def send_ready(self, ready: SupervisorBootstrapReady) -> None:
        if self._role != "supervisor":
            raise SupervisorBootstrapTransportError("Only the supervisor endpoint may send readiness.")
        if not isinstance(ready, SupervisorBootstrapReady):
            raise TypeError("ready must be a SupervisorBootstrapReady")
        with self._lock:
            self._ensure_open()
            if self._sent:
                raise SupervisorBootstrapTransportError("Bootstrap response can be sent only once.")
            self._sent = True
            self._write_frame(ready.to_json(), maximum=_MAX_READY_BYTES)

    def receive_ready(self, *, expected_nonce: str) -> SupervisorBootstrapReady:
        if self._role != "parent":
            raise SupervisorBootstrapTransportError("Only the parent endpoint may receive readiness.")
        with self._lock:
            self._ensure_open()
            if self._received:
                raise SupervisorBootstrapTransportError("Bootstrap response can be received only once.")
            self._received = True
            raw = self._read_frame(maximum=_MAX_READY_BYTES)
            try:
                return SupervisorBootstrapReady.from_json(raw, expected_nonce=expected_nonce)
            except SupervisorBootstrapError as exc:
                # The same response pipe carries a bounded startup diagnostic
                # when initialization fails after the request was consumed.
                try:
                    value = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    raise
                if (
                    isinstance(value, dict)
                    and set(value) == {"kind", "error_type", "detail"}
                    and value.get("kind") == "startup_error"
                    and isinstance(value.get("error_type"), str)
                    and isinstance(value.get("detail"), str)
                ):
                    error_type = value["error_type"][:80]
                    detail = value["detail"][:240].replace("\\r", " ").replace("\\n", " ")
                    raise SupervisorBootstrapTransportError(
                        f"Supervisor startup failed: {error_type}: {detail}"
                    ) from exc
                raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            handles = (self._read_handle, self._write_handle)
        first_error: Exception | None = None
        for handle in handles:
            try:
                self._api.close(handle)
            except Exception as exc:
                first_error = first_error or exc
        if first_error is not None:
            raise SupervisorBootstrapTransportError("Could not close bootstrap pipe handles.") from first_error

    def __enter__(self) -> "WindowsSupervisorBootstrapChannel":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", ctypes.c_ulong),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", ctypes.c_int),
    ]


class _WindowsBootstrapPipeApi:
    """Minimal native anonymous-pipe API; parent handles are non-inheritable."""

    HANDLE_FLAG_INHERIT = 0x00000001
    ERROR_BROKEN_PIPE = 109
    ERROR_NO_DATA = 232

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Native Windows bootstrap pipes are Windows-only.")
        self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._bind("CreatePipe", [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                  ctypes.POINTER(_SECURITY_ATTRIBUTES), ctypes.c_ulong], ctypes.c_int)
        self._bind("SetHandleInformation", [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong], ctypes.c_int)
        self._bind("ReadFile", [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                                ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p], ctypes.c_int)
        self._bind("WriteFile", [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                                 ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p], ctypes.c_int)
        self._bind("CloseHandle", [ctypes.c_void_p], ctypes.c_int)

    def _bind(self, name: str, args: list[Any], result: Any) -> None:
        fn = getattr(self._k, name)
        fn.argtypes, fn.restype = args, result

    @staticmethod
    def _raise(operation: str) -> None:
        code = ctypes.get_last_error()
        raise OSError(code, f"{operation} failed", None, code)

    def create_pair(self) -> tuple[int, int, int, int]:
        sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, 1)
        request_read, request_write = ctypes.c_void_p(), ctypes.c_void_p()
        ready_read, ready_write = ctypes.c_void_p(), ctypes.c_void_p()
        opened: list[int] = []
        try:
            if not self._k.CreatePipe(ctypes.byref(request_read), ctypes.byref(request_write), ctypes.byref(sa), 0):
                self._raise("CreatePipe(request)")
            opened.extend((int(request_read.value), int(request_write.value)))
            if not self._k.CreatePipe(ctypes.byref(ready_read), ctypes.byref(ready_write), ctypes.byref(sa), 0):
                self._raise("CreatePipe(ready)")
            opened.extend((int(ready_read.value), int(ready_write.value)))
            for handle in (request_write.value, ready_read.value):
                if not self._k.SetHandleInformation(handle, self.HANDLE_FLAG_INHERIT, 0):
                    self._raise("SetHandleInformation(parent pipe end)")
            return tuple(opened)  # type: ignore[return-value]
        except BaseException:
            for handle in opened:
                self._k.CloseHandle(handle)
            raise

    def read(self, handle: int, size: int) -> bytes:
        buffer = ctypes.create_string_buffer(size)
        count = ctypes.c_ulong()
        if not self._k.ReadFile(handle, buffer, size, ctypes.byref(count), None):
            code = ctypes.get_last_error()
            if code in (self.ERROR_BROKEN_PIPE, self.ERROR_NO_DATA):
                return b""
            raise OSError(code, "ReadFile(bootstrap pipe) failed", None, code)
        return buffer.raw[:count.value]

    def write(self, handle: int, payload: bytes) -> int:
        buffer = ctypes.create_string_buffer(payload, len(payload))
        count = ctypes.c_ulong()
        if not self._k.WriteFile(handle, buffer, len(payload), ctypes.byref(count), None):
            self._raise("WriteFile(bootstrap pipe)")
        return int(count.value)

    def close(self, handle: int) -> None:
        if not self._k.CloseHandle(handle):
            self._raise("CloseHandle(bootstrap pipe)")
