from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import re
import unicodedata
from dataclasses import dataclass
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
        return self.control_server.authenticator.authenticate(
            self.headers.get("Authorization")
        )

    def do_GET(self) -> None:
        if not self._is_loopback_request():
            self._send_json(403, {"error": "loopback_only"})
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

    def do_POST(self) -> None:
        if not self._is_loopback_request():
            self._send_json(403, {"error": "loopback_only"})
            return
        if self.path != _COMMAND_PATH:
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
            if not isinstance(body, dict) or set(body) - {"command_id", "name", "payload"}:
                raise ValueError("Unexpected command envelope fields.")
            command_id = body.get("command_id")
            name = body.get("name")
            payload = body.get("payload", {})
            if not isinstance(command_id, str) or not isinstance(name, str):
                raise ValueError("command_id and name are required strings.")
            if not isinstance(payload, dict):
                raise ValueError("payload must be a JSON object.")
            command = ControlCommand(
                command_id=command_id,
                name=name,
                actor=actor,
                payload=payload,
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
        super().__init__(server_address, _ControlRequestHandler)


class ControlHttpServer:
    """Explicitly started IPv4-loopback HTTP transport for the shared Control API."""

    __slots__ = ("_server",)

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

    @property
    def address(self) -> tuple[str, int]:
        host, port = self._server.server_address[:2]
        return str(host), int(port)

    def serve_forever(self, *, poll_interval: float = 0.25) -> None:
        self._server.serve_forever(poll_interval=poll_interval)

    def shutdown(self) -> None:
        self._server.shutdown()

    def close(self) -> None:
        self._server.server_close()

    def __enter__(self) -> "ControlHttpServer":
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.shutdown()
        self.close()
