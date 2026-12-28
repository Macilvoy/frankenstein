import json
import threading
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import pytest

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.leases import CredentialLease, CredentialLeaseError
from core.credentials.providers import CredentialValue
from core.credentials.state import CredentialIdentity, CredentialLifecycleStorage
from core.inference_ipc_protocol import FrameKind, InferenceFrame, decode_control
from integrations.contracts import ModelDescriptor
from integrations.local_model_endpoint import LocalModelSelection
from integrations.local_model_inference_gateway import (
    LOCAL_MODEL_CREDENTIAL_ID,
    LocalModelInferenceGatewayError,
    LocalModelInferenceGatewayHandler,
    LocalModelInferenceHandlerFactory,
)


class FakeModelDiscovery:
    def __init__(self, model_ids=None):
        self.model_ids = list(model_ids or ["unsloth/Qwen4-32B-GGUF"])
        self.calls = 0

    def discover(self, api_key, *, preferred_model_id=None):
        assert api_key == "test-local-key"
        model_id = preferred_model_id or self.model_ids[min(self.calls, len(self.model_ids) - 1)]
        self.calls += 1
        return LocalModelSelection(
            ModelDescriptor(
                identifier=model_id,
                provider="local-openai-compatible",
                display_name=model_id,
                context_window=32768,
                max_output_tokens=4096,
                local=True,
            ),
            "127.0.0.1",
            49994,
        )


def _lease(execution_id="execution-123", value="test-local-key"):
    return CredentialLease(
        execution_id=execution_id,
        harness_id="frankenstein",
        credentials={LOCAL_MODEL_CREDENTIAL_ID: CredentialValue(value)},
        allowed_credential_ids=frozenset({LOCAL_MODEL_CREDENTIAL_ID}),
    )


def _handler(tmp_path, *, lease=None, port=49994, model_discovery=None):
    return LocalModelInferenceGatewayHandler(
        lease=lease or _lease(),
        audit_storage=CredentialAuditStorage(tmp_path / "audit", scope="user-global"),
        execution_id="execution-123",
        target_harness="hermes",
        task_id="task-123",
        attempt_id="attempt-123",
        upstream_port=port,
        timeout_seconds=3,
        model_discovery=model_discovery or FakeModelDiscovery(),
    )


def test_gateway_forwards_only_allowlisted_openai_request_and_streams_response(tmp_path):
    captured = {}
    response_body = b"z" * 150_000

    class UpstreamHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            captured["path"] = self.path
            captured["authorization"] = self.headers.get("Authorization")
            captured["content_type"] = self.headers.get("Content-Type")
            captured["accept"] = self.headers.get("Accept")
            captured["body"] = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    handler = _handler(tmp_path, port=server.server_port)
    stream_id = uuid4()
    frames = []
    completed = threading.Event()
    body = json.dumps({"model": "client-selected", "messages": [{"role": "user", "content": "hello"}]}).encode()
    expected_body = json.dumps({
        "model": "unsloth/Qwen4-32B-GGUF",
        "messages": [{"role": "user", "content": "hello"}],
    }, separators=(",", ":")).encode()

    def send_frame(frame):
        frames.append(frame)
        if frame.kind is FrameKind.RESPONSE_END:
            completed.set()

    try:
        handler.handle_frame(
            InferenceFrame(
                FrameKind.REQUEST_START,
                stream_id,
                json.dumps({
                    "method": "POST",
                    "path": "/v1/chat/completions",
                    "headers": {
                        "content-type": "application/json",
                        "accept": "text/event-stream",
                    },
                }).encode(),
            ),
            send_frame,
        )
        handler.handle_frame(InferenceFrame(FrameKind.REQUEST_DATA, stream_id, body), send_frame)
        handler.handle_frame(InferenceFrame(FrameKind.REQUEST_END, stream_id), send_frame)

        assert completed.wait(5)
        assert captured == {
            "path": "/v1/chat/completions",
            "authorization": "Bearer test-local-key",
            "content_type": "application/json",
            "accept": "text/event-stream",
            "body": expected_body,
        }
        assert frames[0].kind is FrameKind.RESPONSE_START
        assert frames[-1].kind is FrameKind.RESPONSE_END
        data_frames = [frame for frame in frames if frame.kind is FrameKind.RESPONSE_DATA]
        assert b"".join(frame.payload for frame in data_frames) == response_body
        assert all(len(frame.payload) <= 64 * 1024 for frame in data_frames)
        assert "test-local-key" not in repr(handler)
    finally:
        handler.close()
        server.shutdown()
        server.server_close()
        server_thread.join(timeout=2)

    assert handler._lease.closed
    audit_events = handler._audit_storage.verify()
    assert audit_events[-1].event_type == "credential.lease_closed"
    assert "test-local-key" not in repr(audit_events)



def test_gateway_tracks_model_swaps_between_requests_in_same_execution(tmp_path):
    captured_models = []

    class UpstreamHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            captured_models.append(payload["model"])
            body = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    discovery = FakeModelDiscovery(["model/first", "model/second"])
    handler = _handler(tmp_path, port=server.server_port, model_discovery=discovery)

    try:
        for index in range(2):
            stream_id = uuid4()
            frames = []
            completed = threading.Event()

            def send_frame(frame):
                frames.append(frame)
                if frame.kind is FrameKind.RESPONSE_END:
                    completed.set()

            metadata = {
                "method": "POST",
                "path": "/v1/chat/completions",
                "headers": {"content-type": "application/json"},
            }
            handler.handle_frame(
                InferenceFrame(FrameKind.REQUEST_START, stream_id, json.dumps(metadata).encode()),
                send_frame,
            )
            handler.handle_frame(
                InferenceFrame(
                    FrameKind.REQUEST_DATA,
                    stream_id,
                    json.dumps({"model": "stale-config", "messages": []}).encode(),
                ),
                send_frame,
            )
            handler.handle_frame(InferenceFrame(FrameKind.REQUEST_END, stream_id), send_frame)
            assert completed.wait(5)
        assert captured_models == ["model/first", "model/second"]
        assert handler.model_id == "model/second"
    finally:
        handler.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)

@pytest.mark.parametrize(
    ("metadata", "expected_code"),
    [
        (
            {"method": "POST", "path": "https://attacker.invalid/v1/chat/completions"},
            "route_not_allowed",
        ),
        (
            {
                "method": "POST",
                "path": "/v1/chat/completions",
                "headers": {"authorization": "Bearer attacker"},
            },
            "invalid_request",
        ),
        (
            {
                "method": "GET",
                "path": "/v1/chat/completions",
            },
            "route_not_allowed",
        ),
        (
            {
                "method": "POST",
                "path": "/v1/chat/completions",
                "headers": {"Accept": "application/json", "accept": "text/event-stream"},
            },
            "invalid_request",
        ),
    ],
)
def test_gateway_rejects_untrusted_route_and_header_metadata(tmp_path, metadata, expected_code):
    handler = _handler(tmp_path)
    stream_id = uuid4()
    frames = []
    send_frame = frames.append

    handler.handle_frame(
        InferenceFrame(FrameKind.REQUEST_START, stream_id, json.dumps(metadata).encode()),
        send_frame,
    )
    handler.handle_frame(InferenceFrame(FrameKind.REQUEST_END, stream_id), send_frame)

    assert len(frames) == 1
    assert frames[0].kind is FrameKind.ERROR
    assert decode_control(frames[0]) == {"code": expected_code}
    handler.close()


def test_gateway_rejects_duplicate_json_fields_in_request_body(tmp_path):
    handler = _handler(tmp_path)
    stream_id = uuid4()
    frames = []
    send_frame = frames.append
    metadata = {
        "method": "POST",
        "path": "/v1/chat/completions",
        "headers": {"content-type": "application/json"},
    }

    handler.handle_frame(
        InferenceFrame(FrameKind.REQUEST_START, stream_id, json.dumps(metadata).encode()),
        send_frame,
    )
    handler.handle_frame(
        InferenceFrame(
            FrameKind.REQUEST_DATA,
            stream_id,
            b'{"model":"one","model":"two"}',
        ),
        send_frame,
    )
    handler.handle_frame(InferenceFrame(FrameKind.REQUEST_END, stream_id), send_frame)

    assert len(frames) == 1
    assert frames[0].kind is FrameKind.ERROR
    assert decode_control(frames[0]) == {"code": "invalid_request"}
    handler.close()


def test_gateway_lease_factory_initializes_and_resolves_user_global_credential(tmp_path):
    class FakeProvider:
        provider_id = "os_credential_store"

        def resolve(self, reference):
            assert reference.id == LOCAL_MODEL_CREDENTIAL_ID
            return CredentialValue("test-local-key")

    policy_path = (
        Path(__file__).resolve().parents[1]
        / "config"
        / "credential-authorization-policy.json"
    )
    factory = LocalModelInferenceHandlerFactory(
        policy_path=policy_path,
        lifecycle_directory=tmp_path / "lifecycle",
        audit_directory=tmp_path / "audit",
        provider_factory=FakeProvider,
        model_discovery=FakeModelDiscovery(),
    )

    handler = factory("task-123", "attempt-123", "hermes", "execution-456")
    assert handler.model_id == "unsloth/Qwen4-32B-GGUF"
    assert handler.model.context_window == 32768

    try:
        value = handler._lease.get(
            LOCAL_MODEL_CREDENTIAL_ID,
            execution_id="execution-456",
            harness_id="frankenstein",
        )
        assert value.reveal() == "test-local-key"
        storage = CredentialLifecycleStorage(
            tmp_path / "lifecycle",
            permitted_scope="user-global",
        )
        record = storage.get(
            CredentialIdentity("user-global", LOCAL_MODEL_CREDENTIAL_ID)
        )
        assert record is not None
        assert record.status == "active"
    finally:
        handler.close()

    audit = CredentialAuditStorage(tmp_path / "audit", scope="user-global").verify()
    assert [event.event_type for event in audit][-3:] == [
        "credential.lease_created",
        "credential.resolved",
        "credential.lease_closed",
    ]
    assert "test-local-key" not in repr(audit)


def test_gateway_factory_fails_closed_for_revoked_credential(tmp_path):
    class FakeProvider:
        provider_id = "os_credential_store"

        def resolve(self, _reference):
            return CredentialValue("test-local-key")

    policy_path = (
        __import__("pathlib").Path(__file__).resolve().parents[1]
        / "config"
        / "credential-authorization-policy.json"
    )
    lifecycle_directory = tmp_path / "lifecycle"
    factory = LocalModelInferenceHandlerFactory(
        policy_path=policy_path,
        lifecycle_directory=lifecycle_directory,
        audit_directory=tmp_path / "audit",
        provider_factory=FakeProvider,
        model_discovery=FakeModelDiscovery(),
    )
    handler = factory("task-123", "attempt-123", "omp", "execution-1")
    existing_lease = handler._lease
    storage = CredentialLifecycleStorage(
        lifecycle_directory,
        permitted_scope="user-global",
    )
    identity = CredentialIdentity("user-global", LOCAL_MODEL_CREDENTIAL_ID)
    storage.update(identity, status="revoked", operation="revoked")
    with pytest.raises(CredentialLeaseError):
        existing_lease.get(
            LOCAL_MODEL_CREDENTIAL_ID,
            execution_id="execution-1",
            harness_id="frankenstein",
        )
    handler.close()

    with pytest.raises(LocalModelInferenceGatewayError, match="revoked"):
        factory("task-123", "attempt-124", "omp", "execution-2")


def test_gateway_factory_rejects_unapproved_harness_without_resolving_key(tmp_path):
    calls = []

    class FakeProvider:
        provider_id = "os_credential_store"

        def resolve(self, _reference):
            calls.append("resolve")
            return CredentialValue("test-local-key")

    factory = LocalModelInferenceHandlerFactory(
        policy_path=(
            __import__("pathlib").Path(__file__).resolve().parents[1]
            / "config"
            / "credential-authorization-policy.json"
        ),
        lifecycle_directory=tmp_path / "lifecycle",
        audit_directory=tmp_path / "audit",
        provider_factory=FakeProvider,
        model_discovery=FakeModelDiscovery(),
    )

    with pytest.raises(LocalModelInferenceGatewayError, match="not permitted"):
        factory("task-123", "attempt-123", "codex", "execution-123")
    assert calls == []


def test_gateway_factory_fails_closed_when_any_credential_policy_layer_denies(tmp_path):
    source_policy = Path(__file__).resolve().parents[1] / "config" / "credential-authorization-policy.json"
    policy_data = json.loads(source_policy.read_text(encoding="utf-8"))
    for layer in policy_data["layers"].values():
        layer["allow"] = [
            rule for rule in layer["allow"]
            if rule.get("credential_id") != LOCAL_MODEL_CREDENTIAL_ID
        ]
    denied_policy = tmp_path / "denied-policy.json"
    denied_policy.write_text(json.dumps(policy_data), encoding="utf-8")
    calls = []

    class FakeProvider:
        provider_id = "os_credential_store"

        def resolve(self, _reference):
            calls.append("resolve")
            return CredentialValue("test-local-key")

    factory = LocalModelInferenceHandlerFactory(
        policy_path=denied_policy,
        lifecycle_directory=tmp_path / "lifecycle",
        audit_directory=tmp_path / "audit",
        provider_factory=FakeProvider,
        model_discovery=FakeModelDiscovery(),
    )

    with pytest.raises(LocalModelInferenceGatewayError):
        factory("task-123", "attempt-123", "hermes", "execution-123")
    assert calls == []
