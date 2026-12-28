"""Loopback HTTP adapter for the execution-scoped inference named pipe.

The bridge accepts only a per-execution local capability, strips it before
framing requests, and multiplexes bounded response streams over one trusted
pipe client. It never receives or stores the upstream model credential.
"""
from __future__ import annotations

import hmac
import http.server
import ipaddress
import json
import queue
import re
import threading
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID, uuid4

from core.inference_ipc_protocol import (
    FrameKind,
    InferenceFrame,
    InferenceProtocolError,
    decode_control,
)

MAX_HTTP_REQUEST_BYTES = 16 * 1024 * 1024
HTTP_BODY_CHUNK_BYTES = 64 * 1024
MAX_CONCURRENT_HTTP_REQUESTS = 8
DEFAULT_STREAM_QUEUE_DEPTH = 8
DEFAULT_RESPONSE_TIMEOUT_SECONDS = 600.0
_WAKE = object()


class WindowsInferenceHttpBridgeError(RuntimeError):
    """Safe local HTTP-to-pipe bridge failure."""


class _RequestTooLarge(Exception):
    pass


class _MalformedHttpRequest(Exception):
    pass


@dataclass(slots=True)
class _StreamChannel:
    stream_id: UUID
    frames: queue.Queue[Any]
    lock: threading.Lock = field(default_factory=threading.Lock)
    error: WindowsInferenceHttpBridgeError | None = None
    cancel_sent: bool = False


class _InferencePipeMultiplexer:
    """One pipe reader dispatches bounded response queues by stream UUID."""

    def __init__(
        self,
        client: Any,
        *,
        max_streams: int = MAX_CONCURRENT_HTTP_REQUESTS,
        queue_depth: int = DEFAULT_STREAM_QUEUE_DEPTH,
    ) -> None:
        for name in ("connect", "send_frame", "receive_frame", "cancel", "close"):
            if not callable(getattr(client, name, None)):
                raise WindowsInferenceHttpBridgeError("Inference pipe client is invalid.")
        if type(max_streams) is not int or not 1 <= max_streams <= 8:
            raise WindowsInferenceHttpBridgeError("Inference stream limit is invalid.")
        if type(queue_depth) is not int or not 1 <= queue_depth <= 32:
            raise WindowsInferenceHttpBridgeError("Inference response queue limit is invalid.")

        self._client = client
        self._max_streams = max_streams
        self._queue_depth = queue_depth
        self._lock = threading.RLock()
        self._channels: dict[UUID, _StreamChannel] = {}
        self._stop = threading.Event()
        self._reader: threading.Thread | None = None
        self._closed = False

    def start(self) -> None:
        with self._lock:
            if self._closed or self._reader is not None:
                raise WindowsInferenceHttpBridgeError("Inference pipe multiplexer cannot start.")
        try:
            self._client.connect()
        except Exception:
            raise WindowsInferenceHttpBridgeError("Inference pipe connection failed.") from None
        reader = threading.Thread(
            target=self._read_loop,
            name="frankenstein-inference-pipe-reader",
            daemon=True,
        )
        with self._lock:
            self._reader = reader
        reader.start()

    def open_stream(self, stream_id: UUID) -> _StreamChannel:
        if not isinstance(stream_id, UUID):
            raise WindowsInferenceHttpBridgeError("Inference stream identity is invalid.")
        with self._lock:
            if self._closed:
                raise WindowsInferenceHttpBridgeError("Inference pipe is closed.")
            if stream_id in self._channels:
                raise WindowsInferenceHttpBridgeError("Inference stream already exists.")
            if len(self._channels) >= self._max_streams:
                raise WindowsInferenceHttpBridgeError("Inference stream limit was reached.")
            channel = _StreamChannel(
                stream_id=stream_id,
                frames=queue.Queue(maxsize=self._queue_depth),
            )
            self._channels[stream_id] = channel
            return channel

    def send_frame(self, frame: InferenceFrame) -> None:
        if not isinstance(frame, InferenceFrame):
            raise WindowsInferenceHttpBridgeError("Inference frame is invalid.")
        with self._lock:
            if self._closed:
                raise WindowsInferenceHttpBridgeError("Inference pipe is closed.")
        try:
            self._client.send_frame(frame)
        except Exception:
            raise WindowsInferenceHttpBridgeError("Inference pipe write failed.") from None

    def receive_frame(
        self,
        channel: _StreamChannel,
        *,
        timeout: float,
    ) -> InferenceFrame:
        try:
            item = channel.frames.get(timeout=timeout)
        except queue.Empty:
            with channel.lock:
                if channel.error is not None:
                    raise channel.error
            raise TimeoutError("inference_response_timeout") from None
        if item is _WAKE:
            with channel.lock:
                error = channel.error
            raise error or WindowsInferenceHttpBridgeError(
                "Inference response stream was interrupted."
            )
        if not isinstance(item, InferenceFrame):
            raise WindowsInferenceHttpBridgeError("Inference response frame is invalid.")
        return item

    def _send_cancel_once(self, channel: _StreamChannel) -> None:
        with channel.lock:
            if channel.cancel_sent:
                return
            channel.cancel_sent = True
        with self._lock:
            if self._closed:
                return
        try:
            self._client.send_frame(
                InferenceFrame(FrameKind.CANCEL, channel.stream_id)
            )
        except Exception:
            pass

    def close_stream(self, channel: _StreamChannel, *, cancel: bool) -> None:
        with self._lock:
            self._channels.pop(channel.stream_id, None)
        if cancel:
            self._send_cancel_once(channel)

    def _wake_channel(
        self,
        channel: _StreamChannel,
        error: WindowsInferenceHttpBridgeError,
    ) -> None:
        with channel.lock:
            if channel.error is None:
                channel.error = error
            while True:
                try:
                    channel.frames.get_nowait()
                except queue.Empty:
                    break
            try:
                channel.frames.put_nowait(_WAKE)
            except queue.Full:
                pass

    def _read_loop(self) -> None:
        failure: WindowsInferenceHttpBridgeError | None = None
        while not self._stop.is_set():
            try:
                frame = self._client.receive_frame()
                if not isinstance(frame, InferenceFrame):
                    raise WindowsInferenceHttpBridgeError("Inference pipe returned an invalid frame.")
            except Exception:
                if not self._stop.is_set():
                    failure = WindowsInferenceHttpBridgeError(
                        "Inference pipe disconnected."
                    )
                break

            with self._lock:
                channel = self._channels.get(frame.stream_id)
            if channel is None:
                continue
            try:
                channel.frames.put_nowait(frame)
            except queue.Full:
                self._wake_channel(
                    channel,
                    WindowsInferenceHttpBridgeError(
                        "Inference response exceeded the local backpressure budget."
                    ),
                )
                self._send_cancel_once(channel)

        if failure is not None:
            with self._lock:
                channels = tuple(self._channels.values())
            for channel in channels:
                self._wake_channel(channel, failure)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
            channels = tuple(self._channels.values())
            self._channels.clear()
            reader = self._reader
        for channel in channels:
            self._wake_channel(
                channel,
                WindowsInferenceHttpBridgeError("Inference bridge is shutting down."),
            )
        try:
            self._client.cancel()
        except Exception:
            pass
        try:
            self._client.close()
        except Exception:
            pass
        if reader is not None and reader is not threading.current_thread():
            reader.join(timeout=5.0)


class _BoundedThreadingHTTPServer(http.server.ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    request_queue_size = MAX_CONCURRENT_HTTP_REQUESTS

    def __init__(self, address, handler, *, bridge, max_concurrency: int):
        self.bridge = bridge
        self._slots = threading.BoundedSemaphore(max_concurrency)
        super().__init__(address, handler)

    def handle_error(self, request, client_address):
        return

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\n"
                    b"Connection: close\r\nContent-Length: 0\r\n\r\n"
                )
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


class _InferenceHttpRequestHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FrankensteinInferenceBridge"
    sys_version = ""

    @property
    def bridge(self) -> "WindowsInferenceHttpBridge":
        return self.server.bridge

    def log_message(self, *_args) -> None:
        return

    def log_error(self, *_args) -> None:
        return

    def do_GET(self) -> None:
        self._handle_inference_request()

    def do_POST(self) -> None:
        self._handle_inference_request()

    def do_HEAD(self) -> None:
        self._send_json_error(405, "method_not_allowed")

    def do_PUT(self) -> None:
        self._send_json_error(405, "method_not_allowed")

    def do_PATCH(self) -> None:
        self._send_json_error(405, "method_not_allowed")

    def do_DELETE(self) -> None:
        self._send_json_error(405, "method_not_allowed")

    def _send_json_error(self, status: int, code: str) -> None:
        body = json.dumps(
            {"error": {"code": code}},
            separators=(",", ":"),
        ).encode("utf-8")
        self.close_connection = True
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            pass

    def _single_header(self, name: str, default: str | None = None) -> str | None:
        values = self.headers.get_all(name) or []
        if len(values) > 1:
            raise _MalformedHttpRequest()
        return values[0] if values else default

    def _authorized(self) -> bool:
        values = self.headers.get_all("Authorization") or []
        hosts = self.headers.get_all("Host") or []
        if len(values) != 1 or len(hosts) != 1:
            return False
        try:
            peer_is_loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
        except (TypeError, ValueError):
            peer_is_loopback = False
        if not peer_is_loopback:
            return False
        expected_hosts = {
            f"127.0.0.1:{self.bridge.port}",
            f"localhost:{self.bridge.port}",
        }
        if hosts[0].casefold() not in expected_hosts:
            return False
        expected = f"Bearer {self.bridge.token}"
        supplied = values[0]
        return isinstance(supplied, str) and hmac.compare_digest(supplied, expected)

    def _validate_request(self) -> tuple[str, str, str, str, int | None]:
        if self.command == "POST" and self.path == "/v1/chat/completions":
            method = "POST"
        elif self.command == "GET" and self.path == "/v1/models":
            method = "GET"
        else:
            raise LookupError("route_not_found")

        content_type = self._single_header("Content-Type", "application/json") or ""
        accept = self._single_header("Accept", "application/json") or "application/json"
        transfer_encoding = self._single_header("Transfer-Encoding")
        content_length_value = self._single_header("Content-Length")

        if any(
            ord(char) < 32 and char != "\t" or ord(char) == 127
            for value in (content_type, accept, transfer_encoding or "", content_length_value or "")
            for char in value
        ):
            raise _MalformedHttpRequest()
        if len(content_type) > 1024 or len(accept) > 1024:
            raise _MalformedHttpRequest()

        normalized_content_type = content_type.strip().casefold()
        if self.command == "POST" and (
            normalized_content_type != "application/json"
            and not normalized_content_type.startswith("application/json;")
        ):
            raise TypeError("unsupported_media_type")

        accepted_values = {part.strip().casefold() for part in accept.split(",")}
        if not accepted_values.issubset({"application/json", "text/event-stream", "*/*"}):
            raise _MalformedHttpRequest()

        if transfer_encoding is not None:
            if transfer_encoding.casefold().strip() != "chunked" or content_length_value is not None:
                raise _MalformedHttpRequest()
            content_length = None
        elif content_length_value is None:
            if self.command == "POST":
                raise ValueError("length_required")
            content_length = 0
        else:
            if not re.fullmatch(r"[0-9]+", content_length_value.strip()):
                raise _MalformedHttpRequest()
            try:
                content_length = int(content_length_value, 10)
            except ValueError:
                raise _MalformedHttpRequest() from None
            if content_length < 0:
                raise _MalformedHttpRequest()

        if self.command == "GET" and (content_length not in (0, None) or transfer_encoding is not None):
            raise _MalformedHttpRequest()
        if content_length is not None and content_length > MAX_HTTP_REQUEST_BYTES:
            raise _RequestTooLarge()

        return self.command, self.path, content_type, accept, content_length

    def _read_body(self, channel: _StreamChannel, content_length: int | None, chunked: bool) -> None:
        if chunked:
            total = 0
            while True:
                line = self.rfile.readline(128)
                if not line or not line.endswith(b"\r\n"):
                    raise _MalformedHttpRequest()
                size_text = line[:-2].split(b";", 1)[0].strip()
                if not size_text or len(size_text) > 16:
                    raise _MalformedHttpRequest()
                if not re.fullmatch(rb"[0-9A-Fa-f]+", size_text):
                    raise _MalformedHttpRequest()
                try:
                    size = int(size_text, 16)
                except ValueError:
                    raise _MalformedHttpRequest() from None
                if size < 0:
                    raise _MalformedHttpRequest()
                if size == 0:
                    trailer_bytes = 0
                    while True:
                        trailer = self.rfile.readline(1024)
                        trailer_bytes += len(trailer)
                        if trailer_bytes > 8192 or not trailer:
                            raise _MalformedHttpRequest()
                        if trailer == b"\r\n":
                            return
                total += size
                if total > MAX_HTTP_REQUEST_BYTES:
                    raise _RequestTooLarge()
                remaining = size
                while remaining:
                    chunk = self.rfile.read(min(HTTP_BODY_CHUNK_BYTES, remaining))
                    if not chunk:
                        raise _MalformedHttpRequest()
                    self.bridge._multiplexer.send_frame(
                        InferenceFrame(FrameKind.REQUEST_DATA, channel.stream_id, chunk)
                    )
                    remaining -= len(chunk)
                if self.rfile.read(2) != b"\r\n":
                    raise _MalformedHttpRequest()

        remaining = content_length or 0
        while remaining:
            chunk = self.rfile.read(min(HTTP_BODY_CHUNK_BYTES, remaining))
            if not chunk:
                raise _MalformedHttpRequest()
            self.bridge._multiplexer.send_frame(
                InferenceFrame(FrameKind.REQUEST_DATA, channel.stream_id, chunk)
            )
            remaining -= len(chunk)

    def _write_chunk(self, payload: bytes) -> None:
        if not payload:
            return
        self.wfile.write(f"{len(payload):X}\r\n".encode("ascii"))
        self.wfile.write(payload)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def _finish_chunked_response(self) -> None:
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def _handle_inference_request(self) -> None:
        self.close_connection = True
        if not self._authorized():
            self._send_json_error(401, "unauthorized")
            return

        try:
            method, path, content_type, accept, content_length = self._validate_request()
        except LookupError:
            self._send_json_error(404, "route_not_found")
            return
        except TypeError:
            self._send_json_error(415, "unsupported_media_type")
            return
        except ValueError:
            self._send_json_error(411, "length_required")
            return
        except _RequestTooLarge:
            self._send_json_error(413, "request_too_large")
            return
        except _MalformedHttpRequest:
            self._send_json_error(400, "invalid_request")
            return

        stream_id = uuid4()
        try:
            channel = self.bridge._multiplexer.open_stream(stream_id)
        except WindowsInferenceHttpBridgeError:
            self._send_json_error(503, "inference_unavailable")
            return

        cancel_stream = True
        response_started = False
        response_content_type = "application/json"
        try:
            metadata = {
                "method": method,
                "path": path,
                "headers": {
                    "content-type": content_type,
                    "accept": accept,
                },
            }
            payload = json.dumps(metadata, separators=(",", ":")).encode("utf-8")
            self.bridge._multiplexer.send_frame(
                InferenceFrame(FrameKind.REQUEST_START, stream_id, payload)
            )
            self._read_body(
                channel,
                content_length,
                self.headers.get("Transfer-Encoding", "").casefold().strip() == "chunked",
            )
            self.bridge._multiplexer.send_frame(
                InferenceFrame(FrameKind.REQUEST_END, stream_id)
            )

            first = self.bridge._multiplexer.receive_frame(
                channel,
                timeout=self.bridge.response_timeout_seconds,
            )
            if first.kind is FrameKind.ERROR:
                cancel_stream = False
                error = decode_control(first)
                code = self._safe_error_code(error)
                self._send_json_error(self._error_status(code), code)
                return
            if first.kind is not FrameKind.RESPONSE_START:
                raise WindowsInferenceHttpBridgeError("Inference response did not start correctly.")

            response_metadata = decode_control(first)
            status = response_metadata.get("status")
            headers = response_metadata.get("headers", {})
            if (
                isinstance(status, bool)
                or not isinstance(status, int)
                or not 200 <= status <= 599
                or not isinstance(headers, dict)
            ):
                raise WindowsInferenceHttpBridgeError("Inference response metadata is invalid.")
            content_type_value = headers.get("content-type", "application/octet-stream")
            if (
                not isinstance(content_type_value, str)
                or len(content_type_value) > 256
                or any(ord(char) < 32 or ord(char) == 127 for char in content_type_value)
            ):
                raise WindowsInferenceHttpBridgeError("Inference response content type is invalid.")
            response_content_type = content_type_value
            self.send_response(status)
            self.send_header("Content-Type", response_content_type)
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Connection", "close")
            if response_content_type.casefold().startswith("text/event-stream"):
                self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            response_started = True

            while True:
                frame = self.bridge._multiplexer.receive_frame(
                    channel,
                    timeout=self.bridge.response_timeout_seconds,
                )
                if frame.kind is FrameKind.RESPONSE_DATA:
                    self._write_chunk(frame.payload)
                elif frame.kind is FrameKind.RESPONSE_END:
                    cancel_stream = False
                    self._finish_chunked_response()
                    break
                elif frame.kind is FrameKind.ERROR:
                    cancel_stream = False
                    error = decode_control(frame)
                    error_body = json.dumps(
                        {"error": {"code": self._safe_error_code(error)}},
                        separators=(",", ":"),
                    ).encode("utf-8")
                    if response_content_type.casefold().startswith("text/event-stream"):
                        error_body = b"data: " + error_body + b"\n\n"
                    self._write_chunk(error_body)
                    self._finish_chunked_response()
                    break
                else:
                    raise WindowsInferenceHttpBridgeError("Inference response frame direction is invalid.")
        except _RequestTooLarge:
            self._send_json_error(413, "request_too_large")
        except TimeoutError:
            if not response_started:
                self._send_json_error(504, "upstream_timeout")
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        except (_MalformedHttpRequest, InferenceProtocolError, WindowsInferenceHttpBridgeError):
            if not response_started:
                self._send_json_error(502, "inference_unavailable")
        except Exception:
            if not response_started:
                self._send_json_error(502, "inference_unavailable")
        finally:
            self.bridge._multiplexer.close_stream(channel, cancel=cancel_stream)

    @staticmethod
    def _error_status(code: str) -> int:
        return {
            "invalid_request": 400,
            "route_not_allowed": 404,
            "request_too_large": 413,
            "credential_unavailable": 503,
            "upstream_timeout": 504,
        }.get(code, 502)

    @staticmethod
    def _safe_error_code(metadata: dict[str, object]) -> str:
        code = metadata.get("code")
        allowed = {
            "invalid_request",
            "route_not_allowed",
            "request_too_large",
            "credential_unavailable",
            "upstream_timeout",
            "upstream_unavailable",
            "upstream_response_failed",
        }
        return code if isinstance(code, str) and code in allowed else "inference_unavailable"


class WindowsInferenceHttpBridge:
    """One execution's bounded loopback HTTP endpoint backed by one pipe client."""

    def __init__(
        self,
        *,
        client: Any,
        token: str,
        port: int = 0,
        max_concurrency: int = MAX_CONCURRENT_HTTP_REQUESTS,
        queue_depth: int = DEFAULT_STREAM_QUEUE_DEPTH,
        response_timeout_seconds: float = DEFAULT_RESPONSE_TIMEOUT_SECONDS,
    ) -> None:
        if not isinstance(token, str) or not 32 <= len(token) <= 256:
            raise WindowsInferenceHttpBridgeError("A per-execution bridge capability is required.")
        if type(port) is not int or not 0 <= port <= 65535:
            raise WindowsInferenceHttpBridgeError("Inference bridge port is invalid.")
        if type(max_concurrency) is not int or not 1 <= max_concurrency <= MAX_CONCURRENT_HTTP_REQUESTS:
            raise WindowsInferenceHttpBridgeError("Inference bridge concurrency is invalid.")
        if (
            isinstance(response_timeout_seconds, bool)
            or not isinstance(response_timeout_seconds, (int, float))
            or not 1 <= response_timeout_seconds <= 600
        ):
            raise WindowsInferenceHttpBridgeError("Inference bridge timeout is invalid.")

        self._token = token
        self._multiplexer = _InferencePipeMultiplexer(
            client,
            max_streams=max_concurrency,
            queue_depth=queue_depth,
        )
        self._requested_port = port
        self._max_concurrency = max_concurrency
        self.response_timeout_seconds = float(response_timeout_seconds)
        self._server: _BoundedThreadingHTTPServer | None = None
        self._server_thread: threading.Thread | None = None
        self._closed = False

    @property
    def token(self) -> str:
        return self._token

    @property
    def port(self) -> int:
        if self._server is None:
            raise WindowsInferenceHttpBridgeError("Inference bridge has not started.")
        return int(self._server.server_address[1])

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1"

    def start(self) -> "WindowsInferenceHttpBridge":
        if self._closed or self._server is not None:
            raise WindowsInferenceHttpBridgeError("Inference bridge cannot be started.")
        try:
            self._multiplexer.start()
            server = _BoundedThreadingHTTPServer(
                ("127.0.0.1", self._requested_port),
                _InferenceHttpRequestHandler,
                bridge=self,
                max_concurrency=self._max_concurrency,
            )
            thread = threading.Thread(
                target=server.serve_forever,
                name="frankenstein-inference-http-bridge",
                daemon=True,
            )
            self._server = server
            self._server_thread = thread
            thread.start()
            return self
        except Exception:
            self.close()
            raise WindowsInferenceHttpBridgeError(
                "Inference HTTP bridge could not start."
            ) from None

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        server = self._server
        if server is not None:
            try:
                server.shutdown()
            except Exception:
                pass
            try:
                server.server_close()
            except Exception:
                pass
        thread = self._server_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=5.0)
        self._multiplexer.close()

    def __enter__(self) -> "WindowsInferenceHttpBridge":
        return self.start()

    def __exit__(self, *_args) -> None:
        self.close()

    def __repr__(self) -> str:
        return (
            "WindowsInferenceHttpBridge("
            f"started={self._server is not None}, "
            f"closed={self._closed}, token=[REDACTED])"
        )
