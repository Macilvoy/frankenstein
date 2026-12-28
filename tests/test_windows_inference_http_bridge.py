from __future__ import annotations

import http.client
import json
import queue
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import UUID

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.leases import CredentialLease
from core.credentials.providers import CredentialValue
from core.inference_ipc_protocol import FrameKind, InferenceFrame, decode_control
from integrations.contracts import ModelDescriptor
from integrations.local_model_endpoint import LocalModelSelection
from integrations.local_model_inference_gateway import (
    LOCAL_MODEL_CREDENTIAL_ID,
    LocalModelInferenceGatewayHandler,
)
from integrations.windows_inference_http_bridge import WindowsInferenceHttpBridge


class FakeModelDiscovery:
    def discover(self, api_key, *, preferred_model_id=None):
        assert api_key == "real-upstream-key"
        model_id = preferred_model_id or "unsloth/Qwen4-32B-GGUF"
        return LocalModelSelection(
            ModelDescriptor(
                identifier=model_id,
                provider="local-openai-compatible",
                display_name=model_id,
                local=True,
            ),
            "127.0.0.1",
            49994,
        )


class FakePipeClient:
    def __init__(self, gateway=None):
        self.gateway = gateway
        self.responses = queue.Queue()
        self.sent_frames = []
        self.closed = threading.Event()

    def connect(self):
        return None

    def send_frame(self, frame):
        if self.closed.is_set():
            raise RuntimeError("closed")
        self.sent_frames.append(frame)
        if self.gateway is not None:
            self.gateway.handle_frame(frame, self.responses.put)

    def receive_frame(self):
        while not self.closed.is_set():
            try:
                return self.responses.get(timeout=0.1)
            except queue.Empty:
                continue
        raise RuntimeError("closed")

    def cancel(self):
        self.closed.set()

    def close(self):
        self.closed.set()


def _lease(value="real-upstream-key"):
    return CredentialLease(
        execution_id="execution-bridge",
        harness_id="frankenstein",
        credentials={LOCAL_MODEL_CREDENTIAL_ID: CredentialValue(value)},
        allowed_credential_ids=frozenset({LOCAL_MODEL_CREDENTIAL_ID}),
    )


def _gateway(tmp_path, upstream_port):
    return LocalModelInferenceGatewayHandler(
        lease=_lease(),
        audit_storage=CredentialAuditStorage(
            tmp_path / "gateway-audit",
            scope="user-global",
        ),
        execution_id="execution-bridge",
        target_harness="hermes",
        task_id="task-bridge",
        attempt_id="attempt-bridge",
        upstream_port=upstream_port,
        timeout_seconds=5,
        model_discovery=FakeModelDiscovery(),
    )


def _request(bridge, *, path="/v1/chat/completions", token="b" * 48, method="POST", body=b"{}"):
    connection = http.client.HTTPConnection("127.0.0.1", bridge.port, timeout=10)
    connection.request(
        method,
        path,
        body=body if method == "POST" else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
    )
    response = connection.getresponse()
    response_body = response.read()
    status = response.status
    headers = dict(response.getheaders())
    connection.close()
    return status, headers, response_body


def test_http_bridge_streams_through_gateway_without_forwarding_bridge_token(tmp_path):
    captured = {}
    response_body = b"data: " + (b"x" * 150_000) + b"\n\n"

    class UpstreamHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            captured["path"] = self.path
            captured["authorization"] = self.headers.get("Authorization")
            captured["body"] = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def log_message(self, *_args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()
    gateway = _gateway(tmp_path, upstream.server_port)
    client = FakePipeClient(gateway)
    bridge = WindowsInferenceHttpBridge(
        client=client,
        token="b" * 48,
        response_timeout_seconds=5,
    ).start()
    body = json.dumps(
        {"model": "local", "messages": [{"role": "user", "content": "hello"}]},
    ).encode("utf-8")

    try:
        status, headers, received = _request(bridge, body=body)

        assert status == 200
        assert headers["Content-Type"] == "text/event-stream"
        assert received == response_body
        assert captured["path"] == "/v1/chat/completions"
        assert captured["authorization"] == "Bearer real-upstream-key"
        assert json.loads(captured["body"])["model"] == "unsloth/Qwen4-32B-GGUF"
        assert json.loads(captured["body"])["messages"] == [{"role": "user", "content": "hello"}]

        start = next(frame for frame in client.sent_frames if frame.kind is FrameKind.REQUEST_START)
        metadata = decode_control(start)
        assert metadata["headers"] == {
            "content-type": "application/json",
            "accept": "text/event-stream",
        }
        assert "authorization" not in metadata["headers"]
        assert "b" * 48 not in repr(client.sent_frames)
        assert "real-upstream-key" not in repr(client.sent_frames)
        assert "b" * 48 not in repr(bridge)
    finally:
        bridge.close()
        gateway.close()
        upstream.shutdown()
        upstream.server_close()
        upstream_thread.join(timeout=2)


def test_http_bridge_supports_chunked_request_bodies(tmp_path):
    captured = {}
    response_body = b'{"id":"local","choices":[]}'

    class UpstreamHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            captured["body"] = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def log_message(self, *_args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()
    gateway = _gateway(tmp_path, upstream.server_port)
    client = FakePipeClient(gateway)
    bridge = WindowsInferenceHttpBridge(
        client=client,
        token="c" * 48,
        response_timeout_seconds=5,
    ).start()
    body = b'{"model":"local","messages":[]}'

    try:
        connection = http.client.HTTPConnection("127.0.0.1", bridge.port, timeout=10)
        connection.putrequest("POST", "/v1/chat/completions")
        connection.putheader("Authorization", f"Bearer {'c' * 48}")
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Accept", "application/json")
        connection.putheader("Transfer-Encoding", "chunked")
        connection.endheaders()
        connection.send(f"{len(body):X}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n")
        response = connection.getresponse()
        received = response.read()
        status = response.status
        connection.close()

        assert status == 200
        assert received == response_body
        assert json.loads(captured["body"])["model"] == "unsloth/Qwen4-32B-GGUF"
        assert json.loads(captured["body"])["messages"] == []
    finally:
        bridge.close()
        gateway.close()
        upstream.shutdown()
        upstream.server_close()
        upstream_thread.join(timeout=2)


def test_http_bridge_rejects_wrong_token_and_unapproved_route_without_pipe_frames():
    client = FakePipeClient()
    bridge = WindowsInferenceHttpBridge(
        client=client,
        token="d" * 48,
        response_timeout_seconds=2,
    ).start()
    try:
        status, _headers, body = _request(bridge, token="x" * 48)
        assert status == 401
        assert json.loads(body)["error"]["code"] == "unauthorized"

        status, _headers, body = _request(bridge, path="/v1/responses", token="d" * 48)
        assert status == 404
        assert json.loads(body)["error"]["code"] == "route_not_found"
        assert client.sent_frames == []
    finally:
        bridge.close()


def test_http_bridge_binds_loopback_and_redacts_per_execution_capability():
    client = FakePipeClient()
    bridge = WindowsInferenceHttpBridge(client=client, token="e" * 48).start()
    try:
        assert bridge.base_url == f"http://127.0.0.1:{bridge.port}/v1"
        assert "e" * 48 not in repr(bridge)
        with socket.create_connection(("127.0.0.1", bridge.port), timeout=2):
            pass
    finally:
        bridge.close()
