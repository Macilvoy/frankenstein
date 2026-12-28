"""Execution-scoped streaming inference over authenticated Windows named pipes.

The native API reuses the existing AppContainer/user/Job Object peer checks,
but uses a separate large-frame transport and protocol from the credential
broker's one-shot RPC.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable
from uuid import UUID

from core.inference_ipc_protocol import (
    MAX_FRAME_BYTES,
    FrameKind,
    InferenceFrame,
    InferenceProtocolError,
    decode_frame,
    encode_frame,
)
from core.inference_stream_state import InferenceStreamValidator, StreamState
from integrations.windows_broker_ipc import (
    ERROR_BROKEN_PIPE,
    ERROR_MORE_DATA,
    ERROR_NO_DATA,
    WindowsBrokerIpcError,
    WindowsBrokerPipeApi,
)

_ENDPOINT_RE = re.compile(r"^[0-9a-f]{32}$")
_SID_RE = re.compile(r"^S-1-(?:[0-9]+-){1,14}[0-9]+$")
_PIPE_PREFIX = r"\\.\pipe\frankenstein-inference-"


class WindowsInferenceIpcError(RuntimeError):
    """Safe inference transport or peer-authentication failure."""


class WindowsInferencePeerDisconnected(WindowsInferenceIpcError):
    """The authenticated harness closed its pipe connection cleanly."""


class WindowsInferencePipeApi(WindowsBrokerPipeApi):
    """Native named-pipe I/O with bounded inference-sized message buffers."""

    def create_server(self, pipe_name: str, user_sid: str, package_sid: str) -> int:
        return super().create_server(
            pipe_name, user_sid, package_sid,
            inbound_buffer_bytes=MAX_FRAME_BYTES + 4,
            outbound_buffer_bytes=MAX_FRAME_BYTES + 4,
        )

    def read_frame(self, handle: int) -> InferenceFrame:
        from ctypes import create_string_buffer, get_last_error, byref
        from ctypes import wintypes

        buffer = create_string_buffer(MAX_FRAME_BYTES + 4)
        returned = wintypes.DWORD()
        if not self.kernel32.ReadFile(
            handle, buffer, len(buffer), byref(returned), None,
        ):
            error = get_last_error()
            if error == ERROR_MORE_DATA:
                raise WindowsInferenceIpcError("Inference frame exceeds the transport limit.")
            if error in (ERROR_BROKEN_PIPE, ERROR_NO_DATA):
                raise WindowsInferencePeerDisconnected("Inference peer disconnected.")
            raise WindowsInferenceIpcError(
                f"ReadFile(inference pipe) failed (Windows error {error})."
            )
        try:
            return decode_frame(buffer.raw[:returned.value])
        except InferenceProtocolError:
            raise WindowsInferenceIpcError("Inference frame validation failed.") from None

    def write_frame(self, handle: int, frame: InferenceFrame) -> None:
        from ctypes import create_string_buffer, get_last_error, byref
        from ctypes import wintypes

        try:
            framed = encode_frame(frame)
        except InferenceProtocolError:
            raise WindowsInferenceIpcError("Inference frame validation failed.") from None
        buffer = create_string_buffer(framed)
        returned = wintypes.DWORD()
        if not self.kernel32.WriteFile(
            handle, buffer, len(framed), byref(returned), None,
        ) or returned.value != len(framed):
            raise WindowsInferenceIpcError(
                f"WriteFile(inference pipe) failed (Windows error {get_last_error()})."
            )


class WindowsInferencePipeServer:
    """Single-client endpoint scoped to one AppContainer and Job Object.

    The endpoint can multiplex a bounded number of request streams over one
    authenticated connection. A handler receives validated inbound request
    frames and may call send_frame from the same or another thread.
    """

    def __init__(
        self,
        *,
        endpoint_id: str,
        user_sid: str,
        package_sid: str,
        job_handle: int,
        on_frame: Callable[[InferenceFrame], None],
        max_active_streams: int = 8,
        max_seen_streams: int = 4096,
        max_request_bytes: int = 16 * 1024 * 1024,
        max_response_bytes: int = 64 * 1024 * 1024,
        api: Any | None = None,
    ) -> None:
        if not isinstance(endpoint_id, str) or not _ENDPOINT_RE.fullmatch(endpoint_id):
            raise WindowsInferenceIpcError("endpoint_id must be lowercase UUID hex.")
        try:
            UUID(hex=endpoint_id)
        except ValueError:
            raise WindowsInferenceIpcError("endpoint_id must be a UUID.") from None
        if not isinstance(user_sid, str) or not _SID_RE.fullmatch(user_sid):
            raise WindowsInferenceIpcError("user_sid is invalid.")
        if not isinstance(package_sid, str) or not _SID_RE.fullmatch(package_sid):
            raise WindowsInferenceIpcError("package_sid is invalid.")
        if type(job_handle) is not int or job_handle <= 0:
            raise WindowsInferenceIpcError("A live execution Job Object handle is required.")
        if not callable(on_frame):
            raise TypeError("on_frame must be callable")
        for name, value, upper in (
            ("max_active_streams", max_active_streams, 64),
            ("max_seen_streams", max_seen_streams, 65536),
        ):
            if type(value) is not int or not 1 <= value <= upper:
                raise ValueError(f"{name} is outside the supported range")
        self.endpoint_id = endpoint_id
        self.user_sid = user_sid
        self.package_sid = package_sid
        self.job_handle = job_handle
        self.pipe_name = _PIPE_PREFIX + endpoint_id
        self._on_frame = on_frame
        for name, value in (
            ("max_request_bytes", max_request_bytes),
            ("max_response_bytes", max_response_bytes),
        ):
            if type(value) is not int or not 1 <= value <= 1024 * 1024 * 1024:
                raise ValueError(f"{name} is outside the supported range")
        self._max_active_streams = max_active_streams
        self._max_seen_streams = max_seen_streams
        self._max_request_bytes = max_request_bytes
        self._max_response_bytes = max_response_bytes
        self._api = api
        self._served = False
        self._active = False
        self._cancel_requested = False
        self._stop_requested = threading.Event()
        self._state_lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._handle: int | None = None
        self._server_thread_id: int | None = None
        self._io_threads: set[int] = set()
        self._streams: dict[UUID, InferenceStreamValidator] = {}
        self._seen_streams: set[UUID] = set()
        self.authenticated_client_pid: int | None = None

    def _track_io_thread(self, active: bool) -> None:
        thread_id = threading.get_native_id()
        with self._state_lock:
            if active:
                self._io_threads.add(thread_id)
            else:
                self._io_threads.discard(thread_id)

    def _accept(self, frame: InferenceFrame, *, outbound: bool) -> None:
        inbound_kinds = {
            FrameKind.REQUEST_START, FrameKind.REQUEST_DATA,
            FrameKind.REQUEST_END, FrameKind.CANCEL,
        }
        outbound_kinds = {
            FrameKind.RESPONSE_START, FrameKind.RESPONSE_DATA,
            FrameKind.RESPONSE_END, FrameKind.ERROR,
        }
        if frame.kind not in (outbound_kinds if outbound else inbound_kinds):
            raise WindowsInferenceIpcError("Inference frame direction is invalid.")
        with self._state_lock:
            validator = self._streams.get(frame.stream_id)
            if frame.kind is FrameKind.REQUEST_START:
                if validator is not None or frame.stream_id in self._seen_streams:
                    raise WindowsInferenceIpcError("Inference stream ID was already used.")
                if len(self._streams) >= self._max_active_streams:
                    raise WindowsInferenceIpcError("Inference stream concurrency limit reached.")
                if len(self._seen_streams) >= self._max_seen_streams:
                    raise WindowsInferenceIpcError("Inference connection stream limit reached.")
                validator = InferenceStreamValidator(
                    frame.stream_id,
                    max_request_bytes=self._max_request_bytes,
                    max_response_bytes=self._max_response_bytes,
                )
                self._streams[frame.stream_id] = validator
                self._seen_streams.add(frame.stream_id)
            if validator is None:
                raise WindowsInferenceIpcError("Inference frame has no active stream.")
            try:
                state = validator.accept(frame)
            except InferenceProtocolError as exc:
                raise WindowsInferenceIpcError(
                    f"Inference stream rejected ({exc.code})."
                ) from None
            if state in (StreamState.COMPLETE, StreamState.CANCELLED, StreamState.FAILED):
                self._streams.pop(frame.stream_id, None)

    def send_frame(self, frame: InferenceFrame) -> None:
        """Send one validated response frame on the authenticated connection."""
        if not isinstance(frame, InferenceFrame):
            raise TypeError("frame must be an InferenceFrame")
        with self._write_lock:
            with self._state_lock:
                handle = self._handle
                if not self._active or handle is None or self._stop_requested.is_set():
                    raise WindowsInferenceIpcError("Inference pipe is not active.")
            self._accept(frame, outbound=True)
            thread_id = threading.get_native_id()
            with self._state_lock:
                if self._stop_requested.is_set() or self._handle != handle:
                    raise WindowsInferenceIpcError("Inference pipe is stopping.")
                self._io_threads.add(thread_id)
            try:
                self._api.write_frame(handle, frame)
            finally:
                with self._state_lock:
                    self._io_threads.discard(thread_id)

    def cancel(self) -> None:
        """Interrupt blocked connect/read/write operations on this endpoint."""
        self._cancel_requested = True
        self._stop_requested.set()
        api = self._api
        cancel = getattr(api, "cancel_synchronous_io", None) if api is not None else None
        if not callable(cancel):
            return
        with self._state_lock:
            thread_ids = set(self._io_threads)
            if self._server_thread_id is not None:
                thread_ids.add(self._server_thread_id)
        for thread_id in thread_ids:
            # Retry briefly to cover cancellation racing the transition into a
            # synchronous ConnectNamedPipe/ReadFile/WriteFile call.
            for _ in range(5):
                cancel(thread_id)
                time.sleep(0.01)

    def serve(self, *, on_listening: Callable[[], None] | None = None) -> None:
        """Accept and authenticate one client, then dispatch frames until closed."""
        if self._served:
            raise WindowsInferenceIpcError("Inference endpoint is single-use.")
        self._served = True
        api = self._api or WindowsInferencePipeApi()
        self._api = api
        connected = False
        self._server_thread_id = threading.get_native_id()
        handle = None
        self._active = True
        try:
            if self._stop_requested.is_set():
                raise WindowsInferenceIpcError("Inference endpoint was cancelled before startup.")
            handle = api.create_server(self.pipe_name, self.user_sid, self.package_sid)
            if on_listening is not None:
                on_listening()
            if self._stop_requested.is_set():
                raise WindowsInferenceIpcError("Inference endpoint was cancelled before connection.")
            api.connect(handle)
            connected = True
            pid = api.authenticate_client(
                handle,
                expected_user_sid=self.user_sid,
                expected_package_sid=self.package_sid,
                job_handle=self.job_handle,
            )
            if type(pid) is not int or pid <= 0:
                raise WindowsInferenceIpcError("Authenticated inference client PID is invalid.")
            self.authenticated_client_pid = pid
            with self._state_lock:
                self._handle = handle
            while not self._stop_requested.is_set():
                self._track_io_thread(True)
                try:
                    frame = api.read_frame(handle)
                finally:
                    self._track_io_thread(False)
                self._accept(frame, outbound=False)
                self._on_frame(frame)
        except WindowsInferencePeerDisconnected:
            # A harness that has consumed its terminal response closes its
            # pipe. Treat that as the normal end of this connection.
            pass
        except (WindowsInferenceIpcError, WindowsBrokerIpcError):
            if not self._cancel_requested:
                raise
        finally:
            with self._write_lock:
                self._active = False
                with self._state_lock:
                    self._handle = None
                    self._streams.clear()
                if handle is not None:
                    try:
                        if connected:
                            api.disconnect(handle)
                    finally:
                        api.close(handle)
            self._server_thread_id = None


class WindowsInferencePipeClient:
    """Harness-side frame client; it never receives or stores upstream credentials."""

    def __init__(self, pipe_name: str, *, api: Any | None = None) -> None:
        if (
            not isinstance(pipe_name, str)
            or not pipe_name.startswith(_PIPE_PREFIX)
            or not _ENDPOINT_RE.fullmatch(pipe_name[len(_PIPE_PREFIX):])
        ):
            raise WindowsInferenceIpcError("Pipe name is outside the inference namespace.")
        self.pipe_name = pipe_name
        self._api = api
        self._handle: int | None = None
        self._state_lock = threading.Lock()
        self._read_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._io_threads: set[int] = set()
        self._closing = False

    def connect(self) -> None:
        with self._state_lock:
            if self._closing:
                raise WindowsInferenceIpcError("Inference client is closed.")
            if self._handle is not None:
                raise WindowsInferenceIpcError("Inference client is already connected.")
            api = self._api or WindowsInferencePipeApi()
            self._api = api
            self._handle = api.connect_client(self.pipe_name)

    def send_frame(self, frame: InferenceFrame) -> None:
        if not isinstance(frame, InferenceFrame):
            raise TypeError("frame must be an InferenceFrame")
        if frame.kind not in (
            FrameKind.REQUEST_START, FrameKind.REQUEST_DATA,
            FrameKind.REQUEST_END, FrameKind.CANCEL,
        ):
            raise WindowsInferenceIpcError("Inference client frame direction is invalid.")
        with self._write_lock:
            thread_id = threading.get_native_id()
            with self._state_lock:
                if self._closing:
                    raise WindowsInferenceIpcError("Inference client is closed.")
                handle = self._handle
                if handle is None:
                    raise WindowsInferenceIpcError("Inference client is not connected.")
                self._io_threads.add(thread_id)
            try:
                self._api.write_frame(handle, frame)
            finally:
                with self._state_lock:
                    self._io_threads.discard(thread_id)

    def receive_frame(self) -> InferenceFrame:
        with self._read_lock:
            thread_id = threading.get_native_id()
            with self._state_lock:
                if self._closing:
                    raise WindowsInferenceIpcError("Inference client is closed.")
                handle = self._handle
                if handle is None:
                    raise WindowsInferenceIpcError("Inference client is not connected.")
                self._io_threads.add(thread_id)
            try:
                frame = self._api.read_frame(handle)
            finally:
                with self._state_lock:
                    self._io_threads.discard(thread_id)
        if frame.kind not in (
            FrameKind.RESPONSE_START, FrameKind.RESPONSE_DATA,
            FrameKind.RESPONSE_END, FrameKind.ERROR,
        ):
            raise WindowsInferenceIpcError("Inference server frame direction is invalid.")
        return frame

    def cancel(self) -> None:
        """Interrupt any blocked client-side read or write."""
        with self._state_lock:
            thread_ids = set(self._io_threads)
        cancel = getattr(self._api, "cancel_synchronous_io", None)
        if callable(cancel):
            for thread_id in thread_ids:
                for _ in range(5):
                    cancel(thread_id)
                    time.sleep(0.01)

    def close(self) -> None:
        with self._state_lock:
            self._closing = True
        self.cancel()
        with self._read_lock:
            with self._write_lock:
                with self._state_lock:
                    handle = self._handle
                    self._handle = None
                if handle is not None:
                    self._api.close(handle)
