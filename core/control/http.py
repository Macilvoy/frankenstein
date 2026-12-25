from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import re
import unicodedata
import time
from urllib.parse import parse_qs
from collections.abc import Mapping
from uuid import uuid4
from dataclasses import dataclass
from threading import RLock
from urllib.parse import urlsplit

from core.control.api import ControlApi
from core.control.contracts import ControlCommand


_MAX_REQUEST_BYTES = 1024 * 1024
_COMMAND_PATH = "/v1/commands"


class ControlHttpConfigurationError(ValueError):
    """Raised when an unsafe HTTP listener configuration is requested."""


@dataclass(frozen=True, slots=True, init=False)
class BearerTokenAuthenticator:
    """Small local capability authenticator for a loopback Control listener.

    The token is supplied by deployment configuration and is never generated,
    persisted, logged, or returned by this module. The returned actor is only
    a claimed identity: ControlApi's configured authorizer must independently
    bind it to the trusted process principal and command policy.
    """

    _token: bytes
    actor: str

    def __init__(self, token: str, *, actor: str) -> None:
        if not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{32,512}", token):
            raise ValueError("The HTTP bearer token must be 32–512 URL-safe characters.")
        if (
            not isinstance(actor, str) or not actor.strip() or actor != actor.strip()
            or any(unicodedata.category(char) in {"Cc", "Cf"} for char in actor)
        ):
            raise ValueError("A non-empty, trimmed actor without control characters is required.")
        object.__setattr__(self, "_token", token.encode("ascii"))
        object.__setattr__(self, "actor", actor)

    def authenticate(self, authorization: str | None) -> str | None:
        if not isinstance(authorization, str):
            return None
        scheme, separator, supplied = authorization.partition(" ")
        if not separator or scheme.casefold() != "bearer" or not supplied:
            return None
        try:
            candidate = supplied.encode("utf-8")
        except UnicodeEncodeError:
            return None
        return self.actor if hmac.compare_digest(candidate, self._token) else None


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON object keys are not permitted.")
        result[key] = value
    return result


class _ControlRequestHandler(BaseHTTPRequestHandler):
    server_version = "FrankensteinControl/1"
    sys_version = ""

    @property
    def control_server(self) -> "_ControlHttpServer":
        return self.server  # type: ignore[return-value]

    def log_message(self, format: str, *args: object) -> None:
        # Request paths and headers can contain sensitive operator metadata.
        return

    def _send_json(self, status: int, payload: object) -> None:
        encoded = json.dumps(
            payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(encoded)
        self.close_connection = True

    def _is_loopback_request(self) -> bool:
        try:
            import ipaddress
            if not ipaddress.ip_address(self.client_address[0]).is_loopback:
                return False
        except (ValueError, IndexError):
            return False
        host = self.headers.get("Host", "")
        if not host or "@" in host or "/" in host or chr(92) in host:
            return False
        try:
            parsed = urlsplit("//" + host)
            return (
                parsed.hostname is not None
                and parsed.hostname.casefold() in {"127.0.0.1", "localhost"}
                and parsed.port in {None, self.control_server.server_port}
                and parsed.username is None
                and parsed.password is None
            )
        except ValueError:
            return False

    def _actor(self) -> str | None:
        with self.control_server.auth_lock:
            return self.control_server.authenticator.authenticate(
                self.headers.get("Authorization")
            )

    def do_GET(self) -> None:
        if not self._is_loopback_request():
            self._send_json(403, {"error": "loopback_only"})
            return
        actor = self._actor()
        if actor is None and self.path.startswith("/v1/"):
            self._send_json(401, {"error": "unauthorized"})
            return
        stream_match = re.fullmatch(
            r"/v1/operations/([A-Za-z0-9][A-Za-z0-9._:-]{0,127})/events/stream",
            urlsplit(self.path).path,
        )
        if stream_match is not None:
            self._stream_operation_events(stream_match.group(1), actor)
            return
        if self.path == "/":
            from core.control.dashboard import DASHBOARD_HTML
            encoded = DASHBOARD_HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
                "connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'",
            )
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(encoded)
            self.close_connection = True
            return
        if self.path != "/health":
            self._send_json(404, {"error": "not_found"})
            return
        if self._actor() is None:
            self._send_json(401, {"error": "unauthorized"})
            return
        self._send_json(200, {"status": "ok", "service": "frankenstein-control"})


    def _stream_operation_events(self, operation_id: str, actor: str | None) -> None:
        if actor is None:
            self._send_json(401, {"error": "unauthorized"})
            return
        parsed = urlsplit(self.path)
        try:
            query = parse_qs(parsed.query, strict_parsing=True, keep_blank_values=True) if parsed.query else {}
            if set(query) - {"after_sequence"} or any(len(values) != 1 for values in query.values()):
                raise ValueError
            raw_cursor = query.get(
                "after_sequence", [self.headers.get("Last-Event-ID", "0")]
            )[0]
            if not re.fullmatch(r"0|[1-9][0-9]{0,15}", raw_cursor):
                raise ValueError
            cursor = int(raw_cursor)
        except ValueError:
            self._send_json(400, {"error": "invalid_event_cursor"})
            return

        def read_page():
            command = ControlCommand(
                command_id=f"http-{uuid4().hex}",
                name="operations.reconnect",
                actor=actor,
                payload={"operation_id": operation_id, "after_sequence": cursor, "limit": 100},
            )
            return self.control_server.control_api.dispatch(command)

        try:
            first = read_page()
        except Exception:
            self._send_json(500, {"error": "event_stream_unavailable"})
            return
        if not first.success:
            status = 404 if first.error and first.error.code == "not_found" else 403
            self._send_json(status, {"error": first.error.code if first.error else "forbidden"})
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        deadline = time.monotonic() + 60.0
        last_version = None

        def emit(event_name: str, payload: object, sequence: int | None = None) -> None:
            prefix = f"id: {sequence}\n" if sequence is not None else ""
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            self.wfile.write(f"{prefix}event: {event_name}\ndata: {encoded}\n\n".encode("utf-8"))
            self.wfile.flush()

        page = first
        try:
            while True:
                data = ControlApi._plain(page.data)
                operation = data.get("operation", {})
                version = operation.get("version") if isinstance(operation, Mapping) else None
                if version != last_version:
                    emit("snapshot", operation)
                    last_version = version
                events = data.get("events", [])
                for event in events:
                    sequence = event.get("sequence") if isinstance(event, Mapping) else None
                    emit("operation", event, sequence if isinstance(sequence, int) else None)
                    if isinstance(sequence, int) and not isinstance(sequence, bool):
                        cursor = max(cursor, sequence)
                if data.get("has_more") is True:
                    page = read_page()
                    if not page.success:
                        emit("stream_error", {"error": "event_replay_failed"})
                        return
                    continue
                if operation.get("state") in {"succeeded", "failed", "cancelled"}:
                    return
                if time.monotonic() >= deadline:
                    emit("stream_end", {"reason": "bounded_stream_timeout", "after_sequence": cursor})
                    return
                self.wfile.write(b": keep-alive\n\n")
                self.wfile.flush()
                time.sleep(0.5)
                page = read_page()
                if not page.success:
                    emit("stream_error", {"error": "event_replay_failed"})
                    return
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            return

    def do_POST(self) -> None:
        if not self._is_loopback_request():
            self._send_json(403, {"error": "loopback_only"})
            return
        if self.path not in {_COMMAND_PATH, "/v1/auth/rotate"}:
            self._send_json(404, {"error": "not_found"})
            return
        actor = self._actor()
        if actor is None:
            self._send_json(401, {"error": "unauthorized"})
            return
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().casefold()
        if content_type != "application/json":
            self._send_json(415, {"error": "content_type_must_be_application_json"})
            return
        length_header = self.headers.get("Content-Length")
        if length_header is None or not re.fullmatch(r"[0-9]{1,8}", length_header):
            self._send_json(411, {"error": "valid_content_length_required"})
            return
        length = int(length_header)
        if length < 1 or length > _MAX_REQUEST_BYTES:
            self._send_json(413, {"error": "request_body_too_large_or_empty"})
            return
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete request body.")
            decoded = raw.decode("utf-8")
            body = json.loads(decoded, object_pairs_hook=_reject_duplicate_keys)
            if self.path == "/v1/auth/rotate":
                if not isinstance(body, dict) or set(body) != {"new_token"}:
                    raise ValueError("A new_token field is required.")
                try:
                    self.control_server.rotate_token(
                        self.headers.get("Authorization"), body["new_token"],
                    )
                except PermissionError:
                    self._send_json(401, {"error": "unauthorized"})
                    return
                self._send_json(200, {"success": True, "token_rotated": True})
                return
            if not isinstance(body, dict) or set(body) - {"command_id", "name", "payload", "confirmed"}:
                raise ValueError("Unexpected command envelope fields.")
            command_id = body.get("command_id")
            name = body.get("name")
            payload = body.get("payload", {})
            if not isinstance(command_id, str) or not isinstance(name, str):
                raise ValueError("command_id and name are required strings.")
            if not isinstance(payload, dict):
                raise ValueError("payload must be a JSON object.")
            confirmed = body.get("confirmed", False)
            if not isinstance(confirmed, bool):
                raise ValueError("confirmed must be a boolean.")
            command = ControlCommand(
                command_id=command_id,
                name=name,
                actor=actor,
                payload=payload,
                confirmed=confirmed,
            )
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            self._send_json(400, {"error": "invalid_command_envelope"})
            return
        try:
            result = self.control_server.control_api.dispatch(command)
            from core.control.api import ControlApi as _ControlApi
            self._send_json(200, _ControlApi._plain(result))
        except Exception:
            # Do not disclose exception text, paths, credentials, or stack data.
            self._send_json(500, {"error": "control_dispatch_failed"})


class _ControlHttpServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False
    request_queue_size = 16

    def __init__(
        self,
        server_address: tuple[str, int],
        control_api: ControlApi,
        authenticator: BearerTokenAuthenticator,
    ) -> None:
        self.control_api = control_api
        self.authenticator = authenticator
        self.auth_lock = RLock()
        super().__init__(server_address, _ControlRequestHandler)

    def rotate_token(self, authorization: str | None, new_token: object) -> None:
        with self.auth_lock:
            actor = self.authenticator.authenticate(authorization)
            if actor is None:
                raise PermissionError("The current bearer token is invalid.")
            replacement = BearerTokenAuthenticator(new_token, actor=actor)
            self.authenticator = replacement


class ControlHttpServer:
    """Explicitly started IPv4-loopback HTTP transport for the shared Control API."""

    __slots__ = ("_server", "_serving")

    def __init__(
        self,
        control_api: ControlApi,
        authenticator: BearerTokenAuthenticator,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        if not callable(getattr(control_api, "dispatch", None)):
            raise TypeError("control_api must expose a callable dispatch method.")
        if not isinstance(authenticator, BearerTokenAuthenticator):
            raise TypeError("authenticator must be a BearerTokenAuthenticator.")
        if host != "127.0.0.1":
            raise ControlHttpConfigurationError(
                "The Control HTTP listener may bind only to 127.0.0.1."
            )
        if isinstance(port, bool) or not isinstance(port, int) or not 0 <= port <= 65535:
            raise ControlHttpConfigurationError("port must be an integer from 0 to 65535.")
        self._server = _ControlHttpServer((host, port), control_api, authenticator)
        self._serving = False

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def serve_forever(self, *, poll_interval: float = 0.25) -> None:
        self._serving = True
        try:
            self._server.serve_forever(poll_interval=poll_interval)
        finally:
            self._serving = False

    def rotate_token(self, current_token: str, new_token: str) -> None:
        self._server.rotate_token(f"Bearer {current_token}", new_token)

    def shutdown(self) -> None:
        if self._serving:
            self._server.shutdown()

    def close(self) -> None:
        self.shutdown()
        self._server.server_close()

    def __enter__(self) -> "ControlHttpServer":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.shutdown()
        self.close()
