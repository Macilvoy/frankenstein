from __future__ import annotations

import io
import json
from uuid import UUID

from core.credentials.broker_protocol import BrokerResponse
from integrations.windows_broker_mcp_server import (
    WindowsBrokerMcpServer,
    _TOOL_NAME,
)


class FakeBrokerClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def request(self, request):
        self.calls.append(request)
        return self.response


def test_mcp_initialize_and_tools_list_expose_only_fixed_argument_free_operation():
    client = FakeBrokerClient(BrokerResponse(
        request_id="11111111-1111-4111-8111-111111111111",
        outcome="success",
        result={"ok": True},
    ))
    server = WindowsBrokerMcpServer(
        r"\\.\pipe\frankenstein-broker-" + "a" * 32,
        client_factory=lambda _pipe: client,
    )

    initialized = server.handle({
        "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {},
    })
    listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})

    assert initialized["result"]["capabilities"] == {"tools": {}}
    tools = listed["result"]["tools"]
    assert len(tools) == 1
    assert tools[0]["name"] == _TOOL_NAME
    assert tools[0]["inputSchema"]["additionalProperties"] is False
    assert tools[0]["inputSchema"]["properties"] == {}
    assert client.calls == []


def test_mcp_tool_call_sends_fixed_empty_broker_request_and_caches_result():
    client = FakeBrokerClient(BrokerResponse(
        request_id="11111111-1111-4111-8111-111111111111",
        outcome="success",
        result={"full_name": "owner/repo", "private": True},
    ))
    server = WindowsBrokerMcpServer(
        r"\\.\pipe\frankenstein-broker-" + "b" * 32,
        client_factory=lambda _pipe: client,
    )

    first = server.handle({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": _TOOL_NAME, "arguments": {}},
    })
    second = server.handle({
        "jsonrpc": "2.0", "id": 4, "method": "tools/call",
        "params": {"name": _TOOL_NAME, "arguments": {}},
    })

    assert first["result"]["isError"] is False
    rendered = first["result"]["content"][0]["text"]
    assert json.loads(rendered)["full_name"] == "owner/repo"
    assert second["id"] == 4
    assert second["result"] == first["result"]
    assert len(client.calls) == 1
    assert client.calls[0].operation_id == "github.repository.read_metadata.v1"
    assert client.calls[0].arguments == {}
    UUID(client.calls[0].request_id)


def test_mcp_tool_rejects_model_supplied_arguments_without_ipc():
    client = FakeBrokerClient(BrokerResponse(
        request_id="11111111-1111-4111-8111-111111111111",
        outcome="success",
        result={},
    ))
    server = WindowsBrokerMcpServer(
        r"\\.\pipe\frankenstein-broker-" + "c" * 32,
        client_factory=lambda _pipe: client,
    )
    response = server.handle({
        "jsonrpc": "2.0", "id": 5, "method": "tools/call",
        "params": {"name": _TOOL_NAME, "arguments": {"repository": "attacker/repo"}},
    })
    assert response["error"]["code"] == -32602
    assert client.calls == []


def test_mcp_broker_errors_are_safe_and_do_not_expose_provider_details():
    client = FakeBrokerClient(BrokerResponse(
        request_id="11111111-1111-4111-8111-111111111111",
        outcome="error",
        error_code="credential_denied",
    ))
    server = WindowsBrokerMcpServer(
        r"\\.\pipe\frankenstein-broker-" + "d" * 32,
        client_factory=lambda _pipe: client,
    )
    response = server.handle({
        "jsonrpc": "2.0", "id": 6, "method": "tools/call",
        "params": {"name": _TOOL_NAME, "arguments": {}},
    })
    assert response["result"]["isError"] is True
    assert "credential_denied" in response["result"]["content"][0]["text"]


def test_mcp_stdio_server_handles_notifications_and_jsonrpc_messages():
    client = FakeBrokerClient(BrokerResponse(
        request_id="11111111-1111-4111-8111-111111111111",
        outcome="success",
        result={"status": "ok"},
    ))
    server = WindowsBrokerMcpServer(
        r"\\.\pipe\frankenstein-broker-" + "e" * 32,
        client_factory=lambda _pipe: client,
    )
    incoming = io.BytesIO(
        b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        b'{"jsonrpc":"2.0","id":7,"method":"ping"}\n'
        b'{"jsonrpc":"2.0","id":8,"method":"tools/list"}\n'
    )
    outgoing = io.BytesIO()
    server.serve(incoming, outgoing)
    rows = [json.loads(line) for line in outgoing.getvalue().splitlines()]
    assert [row["id"] for row in rows] == [7, 8]
    assert rows[0]["result"] == {}
    assert rows[1]["result"]["tools"][0]["name"] == _TOOL_NAME



def test_mcp_stdio_rejects_oversized_single_line_message():
    client = FakeBrokerClient(BrokerResponse(
        request_id="11111111-1111-4111-8111-111111111111",
        outcome="success",
        result={},
    ))
    server = WindowsBrokerMcpServer(
        r"\\.\pipe\frankenstein-broker-" + "f" * 32,
        client_factory=lambda _pipe: client,
    )
    incoming = io.BytesIO(b" " * (16 * 1024) + b"\n")
    outgoing = io.BytesIO()
    server.serve(incoming, outgoing)
    response = json.loads(outgoing.getvalue())
    assert response["error"]["code"] == -32700
    assert client.calls == []
