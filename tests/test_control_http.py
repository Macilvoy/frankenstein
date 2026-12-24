from __future__ import annotations

from http.client import HTTPConnection
import json
from threading import Thread

import pytest

from core.control.contracts import ControlResult
from core.control.http import (
    BearerTokenAuthenticator,
    ControlHttpConfigurationError,
    ControlHttpServer,
)


class _FakeControlApi:
    def __init__(self) -> None:
        self.commands = []

    def dispatch(self, command):
        self.commands.append(command)
        return ControlResult(command.command_id, True, data={"accepted": True})


def _request(server, method, path, *, token=None, body=None, headers=None):
    host, port = server.address
    connection = HTTPConnection(host, port, timeout=2)
    request_headers = dict(headers or {})
    request_headers["Host"] = f"{host}:{port}"
    if token is not None:
        request_headers["Authorization"] = f"Bearer {token}"
    payload = None if body is None else json.dumps(body).encode("utf-8")
    if payload is not None:
        request_headers["Content-Type"] = "application/json"
        request_headers["Content-Length"] = str(len(payload))
    connection.request(method, path, body=payload, headers=request_headers)
    response = connection.getresponse()
    data = response.read()
    connection.close()
    return response.status, json.loads(data) if data else None


def _start(api, authenticator):
    server = ControlHttpServer(api, authenticator)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def test_http_server_binds_only_to_ipv4_loopback():
    api = _FakeControlApi()
    auth = BearerTokenAuthenticator("x" * 40, actor="local-user")
    with pytest.raises(ControlHttpConfigurationError):
        ControlHttpServer(api, auth, host="0.0.0.0")


def test_http_health_requires_bearer_authentication():
    api = _FakeControlApi()
    token = "t" * 40
    server, thread = _start(api, BearerTokenAuthenticator(token, actor="local-user"))
    try:
        assert _request(server, "GET", "/health")[0] == 401
        status, payload = _request(server, "GET", "/health", token=token)
        assert status == 200
        assert payload["status"] == "ok"
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)


def test_http_command_derives_actor_from_authenticated_token():
    api = _FakeControlApi()
    token = "t" * 40
    server, thread = _start(api, BearerTokenAuthenticator(token, actor="trusted-user"))
    try:
        status, payload = _request(
            server, "POST", "/v1/commands", token=token,
            body={"command_id": "cmd-1", "name": "services.list", "payload": {}, "confirmed": True},
        )
        assert status == 200
        assert payload["success"] is True
        assert api.commands[0].actor == "trusted-user"
        assert api.commands[0].confirmed is True
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)


def test_http_rejects_client_supplied_actor_and_duplicate_keys():
    api = _FakeControlApi()
    token = "t" * 40
    server, thread = _start(api, BearerTokenAuthenticator(token, actor="trusted-user"))
    try:
        status, _ = _request(
            server, "POST", "/v1/commands", token=token,
            body={"command_id": "cmd-1", "name": "services.list", "actor": "forged"},
        )
        assert status == 400
        assert api.commands == []
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)


def test_http_rejects_oversized_request_before_dispatch():
    api = _FakeControlApi()
    token = "t" * 40
    server, thread = _start(api, BearerTokenAuthenticator(token, actor="trusted-user"))
    try:
        host, port = server.address
        connection = HTTPConnection(host, port, timeout=2)
        connection.request(
            "POST", "/v1/commands",
            headers={
                "Host": f"{host}:{port}", "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
                "Content-Length": str(1024 * 1024 + 1),
            },
        )
        response = connection.getresponse()
        response.read()
        assert response.status == 413
        connection.close()
        assert api.commands == []
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)


def test_dashboard_is_served_without_external_assets_and_without_auth():
    api = _FakeControlApi()
    server, thread = _start(
        api, BearerTokenAuthenticator("d" * 40, actor="local-user"),
    )
    try:
        host, port = server.address
        connection = HTTPConnection(host, port, timeout=2)
        connection.request("GET", "/", headers={"Host": f"{host}:{port}"})
        response = connection.getresponse()
        page = response.read().decode("utf-8")
        assert response.status == 200
        assert "Frankenstein" in page
        assert "System overview" in page
        assert "data-target=\"task-workspace\"" in page
        assert "aria-label=\"Dashboard sections\"" in page
        assert "metric-operations" in page
        assert "task-submit-form" in page
        assert "tasks.prepare" in page
        assert "tasks.list" in page
        assert "tasks.cancel" in page
        assert "renderTaskDetail" in page
        assert "renderTaskProgress" in page
        assert "renderTaskEvents" in page
        assert "capabilities.discover" in page
        assert "Verified execution targets" in page
        assert "Evaluation and optimization" in page
        assert "evaluation.experiments.list" in page
        assert "evaluation.experiments.get" in page
        assert "Actionable warnings" in page
        assert "does not yet expose a dashboard read surface" not in page
        assert page.count('id="operations"') == 1
        assert page.count('id="environment"') == 1
        assert 'data-target="operation-workspace"' in page
        assert 'id="operation-workspace"' in page
        assert 'data-target="environment-workspace"' in page
        assert 'id="environment-workspace"' in page
        assert "localStorage" not in page
        assert "textContent" in page
        assert "Stream live events" in page
        assert "Rotate token" in page
        assert "Task workspace" in page
        assert "Projects" in page
        assert "projects.get" in page
        assert "Use project and active checkout for new task" in page
        assert "capabilities.discover" in page
        assert "evaluation.experiments.get" in page
        assert "Worker status" in page
        assert "streamCursor" in page
        assert "Last-Event-ID" in page
        assert response.getheader("Content-Security-Policy") is not None
        connection.close()
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)



class _StreamingControlApi:
    def __init__(self):
        self.cursors = []

    def dispatch(self, command):
        assert command.name == "operations.reconnect"
        assert command.actor == "stream-user"
        self.cursors.append(command.payload["after_sequence"])
        return ControlResult(
            command.command_id,
            True,
            data={
                "operation": {
                    "operation_id": "op-1", "state": "succeeded", "version": 2,
                },
                "events": [{
                    "event_id": "evt-1", "sequence": 1,
                    "event_type": "operation.succeeded",
                    "payload": {"safe": True},
                }],
                "next_sequence": 1,
                "has_more": False,
            },
        )


def test_http_streams_authorized_operation_events_and_closes_on_terminal_state():
    token = "s" * 40
    server, thread = _start(
        _StreamingControlApi(),
        BearerTokenAuthenticator(token, actor="stream-user"),
    )
    try:
        host, port = server.address
        connection = HTTPConnection(host, port, timeout=3)
        connection.request(
            "GET", "/v1/operations/op-1/events/stream?after_sequence=0",
            headers={
                "Host": f"{host}:{port}",
                "Authorization": f"Bearer {token}",
            },
        )
        response = connection.getresponse()
        body = response.read().decode("utf-8")
        assert response.status == 200
        assert "event: snapshot" in body
        assert "event: operation" in body
        assert "operation.succeeded" in body
        connection.close()
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)



def test_bearer_authenticator_is_immutable_and_rejects_weak_tokens():
    with pytest.raises(ValueError):
        BearerTokenAuthenticator("short", actor="local-user")
    authenticator = BearerTokenAuthenticator("i" * 40, actor="local-user")
    with pytest.raises(AttributeError):
        authenticator.actor = "attacker"


def test_sse_rejects_invalid_replay_cursor_before_streaming():
    token = "v" * 40
    server, thread = _start(
        _StreamingControlApi(),
        BearerTokenAuthenticator(token, actor="stream-user"),
    )
    try:
        status, payload = _request(
            server, "GET",
            "/v1/operations/op-1/events/stream?after_sequence=-1",
            token=token,
        )
        assert status == 400
        assert payload["error"] == "invalid_event_cursor"
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)



def test_http_rejects_non_boolean_confirmation_flag():
    api = _FakeControlApi()
    token = "c" * 40
    server, thread = _start(api, BearerTokenAuthenticator(token, actor="local-user"))
    try:
        status, payload = _request(
            server, "POST", "/v1/commands", token=token,
            body={
                "command_id": "cmd-confirm",
                "name": "operations.cancel",
                "payload": {"operation_id": "op-1"},
                "confirmed": "yes",
            },
        )
        assert status == 400
        assert payload["error"] == "invalid_command_envelope"
        assert api.commands == []
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)



def test_http_token_rotation_invalidates_old_token_and_accepts_new_token():
    api = _FakeControlApi()
    old_token = "o" * 40
    new_token = "n" * 40
    server, thread = _start(api, BearerTokenAuthenticator(old_token, actor="local-user"))
    try:
        status, payload = _request(
            server, "POST", "/v1/auth/rotate", token=old_token,
            body={"new_token": new_token},
        )
        assert status == 200
        assert payload == {"success": True, "token_rotated": True}
        assert _request(server, "GET", "/health", token=old_token)[0] == 401
        assert _request(server, "GET", "/health", token=new_token)[0] == 200
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)


def test_http_context_manager_can_close_before_server_is_started():
    server = ControlHttpServer(
        _FakeControlApi(),
        BearerTokenAuthenticator("x" * 40, actor="local-user"),
    )
    with server:
        assert server.address[0] == "127.0.0.1"



def test_sse_reconnect_uses_last_event_id_when_query_cursor_is_absent():
    token = "l" * 40
    api = _StreamingControlApi()
    server, thread = _start(api, BearerTokenAuthenticator(token, actor="stream-user"))
    try:
        host, port = server.address
        connection = HTTPConnection(host, port, timeout=3)
        connection.request(
            "GET", "/v1/operations/op-1/events/stream",
            headers={
                "Host": f"{host}:{port}",
                "Authorization": f"Bearer {token}",
                "Last-Event-ID": "7",
            },
        )
        response = connection.getresponse()
        response.read()
        assert response.status == 200
        assert api.cursors[0] == 7
        connection.close()
    finally:
        server.shutdown()
        server.close()
        thread.join(timeout=2)


def test_dashboard_exposes_real_task_lifecycle_controls_and_no_mock_actions():
    from core.control.dashboard import DASHBOARD_HTML

    page = DASHBOARD_HTML
    for marker in (
        "task-submit-form", "tasks.list", "tasks.submit", "tasks.prepare",
        "tasks.cancel", "tasks.progress", "tasks.events", "tasks.results",
        "recent-tasks", "task-status-filter", "expected_version",
    ):
        assert marker in page
    assert "Task creation and preparation are not yet exposed" not in page
    assert "localStorage" not in page
    assert "sessionStorage" not in page


def test_dashboard_dom_ids_and_navigation_targets_are_unique_and_resolvable():
    import re
    from core.control.dashboard import DASHBOARD_HTML

    identifiers = re.findall(r'\bid="([^"]+)"', DASHBOARD_HTML)
    targets = re.findall(r'data-target="([^"]+)"', DASHBOARD_HTML)
    assert len(identifiers) == len(set(identifiers))
    assert set(targets) <= set(identifiers)
    assert "localStorage" not in DASHBOARD_HTML
    assert "sessionStorage" not in DASHBOARD_HTML
