"""Minimal stdio MCP server exposing only the trusted GitHub metadata operation.

The harness receives no credential or task selector. The only tool accepts an
empty argument object; execution identity is fixed by the supervisor-side pipe.
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Callable
from uuid import uuid4

from core.credentials.broker_protocol import BrokerRequest, BrokerResponse
from integrations.windows_broker_ipc import (
    WindowsBrokerPipeClient,
    WindowsBrokerIpcError,
)

_TOOL_NAME = "github_repository_read_metadata"
_OPERATION_ID = "github.repository.read_metadata.v1"
_PROTOCOL_VERSION = "2024-11-05"
_MAX_LINE_BYTES = 16 * 1024


def _pairs_no_duplicates(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


class WindowsBrokerMcpServer:
    """Serve one fixed, argument-free broker operation over MCP stdio."""

    def __init__(
        self,
        pipe_name: str,
        *,
        client_factory: Callable[[str], Any] = WindowsBrokerPipeClient,
    ) -> None:
        if not callable(client_factory):
            raise TypeError("client_factory must be callable")
        self._client = client_factory(pipe_name)
        self._cached_tool_result: dict[str, Any] | None = None

    @staticmethod
    def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }

    def handle(self, message: Any) -> dict[str, Any] | None:
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return self._error(None, -32600, "Invalid JSON-RPC request.")
        request_id = message.get("id")
        is_notification = "id" not in message
        method = message.get("method")
        if not isinstance(method, str):
            return None if is_notification else self._error(request_id, -32600, "Invalid JSON-RPC request.")

        if method == "notifications/initialized":
            return None
        if method == "initialize":
            params = message.get("params", {})
            if not isinstance(params, dict):
                return self._error(request_id, -32602, "Invalid initialize parameters.")
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "protocolVersion": _PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "frankenstein-credential-broker",
                        "version": "0.1.0",
                    },
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": request_id, "result": {}}
        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": {
                    "tools": [{
                        "name": _TOOL_NAME,
                        "description": (
                            "Read metadata for the GitHub repository configured "
                            "for the current authorized Frankenstein execution."
                        ),
                        "inputSchema": {
                            "type": "object",
                            "properties": {},
                            "additionalProperties": False,
                        },
                    }],
                },
            }
        if method == "tools/call":
            params = message.get("params")
            if not isinstance(params, dict) or params.get("name") != _TOOL_NAME:
                return self._error(request_id, -32602, "Unknown tool or invalid parameters.")
            arguments = params.get("arguments", {})
            if not isinstance(arguments, dict) or arguments:
                return self._error(request_id, -32602, "This tool accepts no arguments.")
            if self._cached_tool_result is not None:
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": self._cached_tool_result,
                }
            broker_request = BrokerRequest(
                request_id=str(uuid4()),
                operation_id=_OPERATION_ID,
                arguments={},
            )
            try:
                response = self._client.request(broker_request)
            except WindowsBrokerIpcError:
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "Credential broker unavailable."}],
                    },
                }
            if not isinstance(response, BrokerResponse):
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": "Credential broker returned an invalid response."}],
                    },
                }
            if response.outcome != "success":
                code = response.error_code or "operation_failed"
                return {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "result": {
                        "isError": True,
                        "content": [{"type": "text", "text": f"Operation failed: {code}"}],
                    },
                }
            rendered = json.dumps(
                dict(response.result or {}),
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
            self._cached_tool_result = {
                "isError": False,
                "content": [{"type": "text", "text": rendered}],
                "structuredContent": dict(response.result or {}),
            }
            return {
                "jsonrpc": "2.0",
                "id": request_id,
                "result": self._cached_tool_result,
            }
        if is_notification:
            return None
        return self._error(request_id, -32601, "Method not found.")

    def serve(self, stdin=None, stdout=None) -> None:
        source = stdin or sys.stdin.buffer
        sink = stdout or sys.stdout.buffer
        while True:
            raw = source.readline(_MAX_LINE_BYTES + 1)
            if not raw:
                return
            if len(raw) > _MAX_LINE_BYTES and not raw.endswith(b"\n"):
                while raw and not raw.endswith(b"\n"):
                    raw = source.readline(_MAX_LINE_BYTES + 1)
                response = self._error(None, -32700, "Request exceeds the message limit.")
            else:
                try:
                    message = json.loads(
                        raw.decode("utf-8", errors="strict"),
                        object_pairs_hook=_pairs_no_duplicates,
                        parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
                    )
                    response = self.handle(message)
                except Exception:
                    response = self._error(None, -32700, "Parse error.")
            if response is not None:
                encoded = json.dumps(
                    response, ensure_ascii=False, allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8") + b"\n"
                sink.write(encoded)
                sink.flush()


def main() -> int:
    pipe_name = os.environ.get("FRANKENSTEIN_CREDENTIAL_BROKER_PIPE")
    if not isinstance(pipe_name, str) or not pipe_name:
        sys.stderr.write("Frankenstein credential broker pipe is not configured.\n")
        return 2
    try:
        WindowsBrokerMcpServer(pipe_name).serve()
    except (OSError, WindowsBrokerIpcError):
        sys.stderr.write("Frankenstein credential broker bridge stopped.\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
