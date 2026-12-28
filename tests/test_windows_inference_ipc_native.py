from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from core.inference_ipc_protocol import FrameKind, InferenceFrame
from integrations.windows_appcontainer_child import WindowsAppContainerChildProcess
from integrations.windows_broker_ipc import WindowsBrokerIpcError
from integrations.windows_appcontainer_profile import WindowsAppContainerProfile
from integrations.windows_inference_ipc import (
    WindowsInferenceIpcError,
    WindowsInferencePipeServer,
)
from integrations.windows_supervisor_deployment import current_process_user_sid


_NATIVE = (
    os.name == "nt"
    and os.environ.get("FRANKENSTEIN_RUN_INFERENCE_IPC_ACCEPTANCE") == "1"
)

_CLIENT_SOURCE = r"""
import json
import os
from uuid import uuid4
from core.inference_ipc_protocol import FrameKind, InferenceFrame
from integrations.windows_inference_ipc import WindowsInferencePipeClient

client = WindowsInferencePipeClient(os.environ["FRANKENSTEIN_INFERENCE_PIPE"])
client.connect()
stream_id = uuid4()
client.send_frame(InferenceFrame(
    FrameKind.REQUEST_START, stream_id,
    b'{"method":"POST","path":"/v1/chat/completions"}',
))
client.send_frame(InferenceFrame(FrameKind.REQUEST_DATA, stream_id, b'{"prompt":"test"}'))
client.send_frame(InferenceFrame(FrameKind.REQUEST_END, stream_id))
chunks = []
while True:
    frame = client.receive_frame()
    if frame.kind is FrameKind.RESPONSE_DATA:
        chunks.append(frame.payload)
    elif frame.kind is FrameKind.ERROR:
        raise RuntimeError("gateway returned an error frame")
    elif frame.kind is FrameKind.RESPONSE_END:
        break
client.close()
print(json.dumps({"response": b"".join(chunks).decode("utf-8")}), flush=True)
"""

_NON_CONTAINER_CLIENT_SOURCE = r"""
import os
from uuid import uuid4
from core.inference_ipc_protocol import FrameKind, InferenceFrame
from integrations.windows_inference_ipc import WindowsInferencePipeClient

client = WindowsInferencePipeClient(os.environ["FRANKENSTEIN_INFERENCE_PIPE"])
client.connect()
client.send_frame(InferenceFrame(
    FrameKind.REQUEST_START, uuid4(),
    b'{"method":"POST","path":"/v1/chat/completions"}',
))
client.receive_frame()
client.close()
"""


def _environment() -> dict[str, str]:
    names = (
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA",
        "APPDATA", "PROGRAMDATA", "USERPROFILE", "PATHEXT", "COMSPEC",
    )
    values = {
        name: value for name in names
        if isinstance((value := os.environ.get(name)), str)
    }
    values["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    return values


@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows inference IPC acceptance opt-in",
)
def test_native_task_appcontainer_profile_resolves_private_local_state():
    task_id = "native-profile-path-" + uuid.uuid4().hex
    profile = WindowsAppContainerProfile.create_for_task(task_id)
    try:
        path = profile.local_app_data_path
        assert os.path.isabs(path)
        assert os.path.basename(path).casefold() == "localstate"
    finally:
        profile.close()
        WindowsAppContainerProfile.delete_for_task(task_id)


@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows inference IPC acceptance opt-in",
)
def test_native_appcontainer_streams_inference_frames_over_authenticated_pipe(tmp_path):
    execution_id = uuid.uuid4().hex
    user_sid = current_process_user_sid()
    child = WindowsAppContainerChildProcess.create_suspended(
        [sys.executable, "-c", _CLIENT_SOURCE],
        cwd=tmp_path,
        environment={
            **_environment(),
            "FRANKENSTEIN_INFERENCE_PIPE": (
                rf"\\.\pipe\frankenstein-inference-{execution_id}"
            ),
        },
        execution_id=execution_id,
    )
    stream_frames = []
    response_sent = threading.Event()
    errors = []
    listening = threading.Event()
    server = None

    def on_frame(frame):
        stream_frames.append(frame)
        if frame.kind is FrameKind.REQUEST_END:
            server.send_frame(InferenceFrame(
                FrameKind.RESPONSE_START, frame.stream_id, b'{"status":200}',
            ))
            server.send_frame(InferenceFrame(
                FrameKind.RESPONSE_DATA, frame.stream_id, b'{"ok":true}',
            ))
            server.send_frame(InferenceFrame(FrameKind.RESPONSE_END, frame.stream_id))
            response_sent.set()

    server = WindowsInferencePipeServer(
        endpoint_id=execution_id,
        user_sid=user_sid,
        package_sid=child.package_sid,
        job_handle=child.job_handle,
        on_frame=on_frame,
    )

    def serve():
        try:
            server.serve(on_listening=listening.set)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert listening.wait(5), "inference named pipe did not become ready"
        child.resume()
        assert child.wait(20) == 0
        assert response_sent.wait(5)
        output = child.stdout.read().decode("utf-8", errors="replace")
        result = json.loads(output.strip())
        assert result == {"response": '{"ok":true}'}
        assert server.authenticated_client_pid == child.pid
        assert [frame.kind for frame in stream_frames] == [
            FrameKind.REQUEST_START, FrameKind.REQUEST_DATA, FrameKind.REQUEST_END,
        ]
    finally:
        server.cancel()
        thread.join(timeout=5)
        child.close()

    assert not thread.is_alive()
    assert errors == []


@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows inference IPC acceptance opt-in",
)
def test_native_same_user_non_appcontainer_cannot_open_inference_stream(tmp_path):
    execution_id = uuid.uuid4().hex
    user_sid = current_process_user_sid()
    child = WindowsAppContainerChildProcess.create_suspended(
        [sys.executable, "-c", "pass"],
        cwd=tmp_path,
        environment=_environment(),
        execution_id=execution_id,
    )
    frames = []
    errors = []
    listening = threading.Event()
    server = WindowsInferencePipeServer(
        endpoint_id=execution_id,
        user_sid=user_sid,
        package_sid=child.package_sid,
        job_handle=child.job_handle,
        on_frame=frames.append,
    )

    def serve():
        try:
            server.serve(on_listening=listening.set)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    environment = _environment()
    environment["FRANKENSTEIN_INFERENCE_PIPE"] = server.pipe_name
    try:
        assert listening.wait(5), "inference named pipe did not become ready"
        result = subprocess.run(
            [sys.executable, "-c", _NON_CONTAINER_CLIENT_SOURCE],
            cwd=tmp_path,
            env=environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
            shell=False,
        )
        thread.join(timeout=5)
        assert result.returncode != 0
        assert len(errors) == 1
        assert isinstance(errors[0], WindowsBrokerIpcError)
        assert "not an AppContainer" in str(errors[0])
        assert frames == []
    finally:
        if thread.is_alive():
            server.cancel()
            thread.join(timeout=5)
        child.close()


@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows inference IPC acceptance opt-in",
)
def test_native_appcontainer_from_another_execution_is_rejected(tmp_path):
    execution_id = uuid.uuid4().hex
    other_execution_id = uuid.uuid4().hex
    user_sid = current_process_user_sid()
    expected_child = WindowsAppContainerChildProcess.create_suspended(
        [sys.executable, "-c", "pass"],
        cwd=tmp_path,
        environment=_environment(),
        execution_id=execution_id,
    )
    client_child = WindowsAppContainerChildProcess.create_suspended(
        [sys.executable, "-c", _NON_CONTAINER_CLIENT_SOURCE],
        cwd=tmp_path,
        environment={
            **_environment(),
            "FRANKENSTEIN_INFERENCE_PIPE": (
                rf"\\.\pipe\frankenstein-inference-{execution_id}"
            ),
        },
        execution_id=other_execution_id,
    )
    frames = []
    errors = []
    listening = threading.Event()
    server = WindowsInferencePipeServer(
        endpoint_id=execution_id,
        user_sid=user_sid,
        package_sid=expected_child.package_sid,
        job_handle=expected_child.job_handle,
        on_frame=frames.append,
    )

    def serve():
        try:
            server.serve(on_listening=listening.set)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert listening.wait(5), "inference named pipe did not become ready"
        client_child.resume()
        assert client_child.wait(15) != 0
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert len(errors) == 1
        assert isinstance(errors[0], WindowsBrokerIpcError)
        assert "package identity mismatch" in str(errors[0])
        assert frames == []
    finally:
        if thread.is_alive():
            server.cancel()
            thread.join(timeout=5)
        client_child.close()
        expected_child.close()


@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows inference IPC acceptance opt-in",
)
def test_native_appcontainer_sibling_process_can_use_private_loopback(tmp_path):
    source = r'''
import json
import os
import socket
import subprocess
import sys
import threading
import time

listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
listener.bind(("127.0.0.1", 0))
listener.listen(4)
port = listener.getsockname()[1]
received = []

def serve():
    deadline = time.monotonic() + 4
    while time.monotonic() < deadline:
        listener.settimeout(1.5)
        try:
            connection, _address = listener.accept()
        except socket.timeout:
            if received:
                break
            continue
        try:
            received.append(connection.recv(32).decode("ascii"))
            connection.sendall(b"loopback-ok")
        finally:
            connection.close()
    listener.close()

thread = threading.Thread(target=serve, daemon=True)
thread.start()
print(json.dumps({"port": port}), flush=True)
time.sleep(0.5)
client = (
    "import socket,sys; "
    "s=socket.create_connection(('127.0.0.1',int(sys.argv[1])),timeout=5); "
    "s.sendall(b'sibling'); "
    "print(s.recv(64).decode('ascii')); "
    "s.close()"
)
environment = {
    key: value for key, value in os.environ.items()
    if key.upper() in {
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
        "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "USERPROFILE",
        "PATHEXT", "COMSPEC",
    }
}
result = subprocess.run(
    [sys.executable, "-c", client, str(port)],
    capture_output=True,
    text=True,
    timeout=10,
    env=environment,
)
thread.join(timeout=5)
print(json.dumps({
    "returncode": result.returncode,
    "stdout": result.stdout.strip(),
    "received": received,
}))
sys.exit(result.returncode)
'''
    child = WindowsAppContainerChildProcess.create_suspended(
        [sys.executable, "-c", source],
        cwd=tmp_path,
        environment=_environment(),
        execution_id=uuid.uuid4().hex,
    )
    host_reachable = False
    try:
        child.resume()
        port_line = child.stdout.readline()
        port = json.loads(port_line)["port"]
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1) as host_socket:
                host_socket.sendall(b"host")
                host_reachable = host_socket.recv(64) == b"loopback-ok"
        except OSError:
            host_reachable = False

        exit_code = child.wait(20)
        output = child.stdout.read()
        assert exit_code == 0, output
        result = json.loads(output)
        assert result["returncode"] == 0
        assert result["stdout"] == "loopback-ok"
        assert "sibling" in result["received"]
        assert "host" not in result["received"]
        assert host_reachable is False, "Host process reached the AppContainer loopback listener."
    finally:
        child.close()


@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows inference IPC acceptance opt-in",
)
def test_native_appcontainer_harness_wrapper_hosts_http_bridge_for_sibling(tmp_path):
    execution_id = uuid.uuid4().hex
    task_id = f"native-wrapper-{execution_id}"
    user_sid = current_process_user_sid()
    token = "f" * 48
    harness_source = r"""
import json
import os
import urllib.request

url = os.environ["FRANKENSTEIN_LOCAL_MODEL_BASE_URL"].rstrip("/") + "/chat/completions"
request = urllib.request.Request(
    url,
    data=b'{"model":"local","messages":[]}',
    headers={
        "Authorization": "Bearer " + os.environ["FRANKENSTEIN_LOCAL_MODEL_API_KEY"],
        "Content-Type": "application/json",
        "Accept": "application/json",
    },
    method="POST",
)
with urllib.request.urlopen(request, timeout=10) as response:
    print(json.dumps({"status": response.status, "body": response.read().decode("utf-8")}))
"""
    wrapper_command = [
        sys.executable,
        "-m",
        "integrations.windows_inference_harness_wrapper",
        "--",
        sys.executable,
        "-c",
        harness_source,
    ]
    child = WindowsAppContainerChildProcess.create_suspended(
        wrapper_command,
        cwd=tmp_path,
        environment={
            **_environment(),
            "FRANKENSTEIN_INFERENCE_PIPE": (
                rf"\\.\pipe\frankenstein-inference-{execution_id}"
            ),
            "FRANKENSTEIN_INFERENCE_HTTP_TOKEN": token,
            "FRANKENSTEIN_HARNESS_ID": "hermes",
            "FRANKENSTEIN_TASK_ID": task_id,
        },
        execution_id=execution_id,
        task_id=task_id,
    )
    received = []
    errors = []
    listening = threading.Event()
    response_sent = threading.Event()
    server = None

    def on_frame(frame):
        received.append(frame)
        if frame.kind is FrameKind.REQUEST_END:
            server.send_frame(InferenceFrame(
                FrameKind.RESPONSE_START,
                frame.stream_id,
                b'{"status":200,"headers":{"content-type":"application/json"}}',
            ))
            server.send_frame(InferenceFrame(
                FrameKind.RESPONSE_DATA,
                frame.stream_id,
                b'{"ok":true}',
            ))
            server.send_frame(InferenceFrame(FrameKind.RESPONSE_END, frame.stream_id))
            response_sent.set()

    server = WindowsInferencePipeServer(
        endpoint_id=execution_id,
        user_sid=user_sid,
        package_sid=child.package_sid,
        job_handle=child.job_handle,
        on_frame=on_frame,
    )

    def serve():
        try:
            server.serve(on_listening=listening.set)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert listening.wait(5), "inference named pipe did not become ready"
        child.resume()
        assert child.wait(30) == 0
        assert response_sent.wait(5)
        output = child.stdout.read().decode("utf-8", errors="replace")
        result = json.loads(output.strip())
        assert result == {"status": 200, "body": '{"ok":true}'}
        assert server.authenticated_client_pid == child.pid
        assert [frame.kind for frame in received] == [
            FrameKind.REQUEST_START,
            FrameKind.REQUEST_DATA,
            FrameKind.REQUEST_END,
        ]
        start = received[0].payload.decode("utf-8")
        assert token not in start
    finally:
        server.cancel()
        thread.join(timeout=5)
        child.close()
        WindowsAppContainerProfile.delete_for_task(task_id)

    assert not thread.is_alive()
    assert errors == []



@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows inference IPC acceptance opt-in",
)
def test_native_appcontainer_wrapper_uses_supervisor_credential_lease(tmp_path):
    import json
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from core.credentials.audit_storage import CredentialAuditStorage
    from core.credentials.leases import CredentialLease
    from core.credentials.providers import CredentialValue
    from integrations.local_model_inference_gateway import (
        LOCAL_MODEL_CREDENTIAL_ID,
        LocalModelInferenceGatewayHandler,
    )

    execution_id = uuid.uuid4().hex
    task_id = f"native-wrapper-credential-{execution_id}"
    user_sid = current_process_user_sid()
    bridge_token = "b" * 48
    upstream_key = "upstream-secret-not-for-harness"
    request_body = b'{"model":"local","messages":[]}'
    response_body = b'{"id":"mock","choices":[{"message":{"role":"assistant","content":"pong"},"finish_reason":"stop"}]}'
    captured = {}
    upstream_called = threading.Event()

    class UpstreamHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            captured["path"] = self.path
            captured["authorization"] = self.headers.get("Authorization")
            captured["body"] = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response_body)))
            self.end_headers()
            self.wfile.write(response_body)
            upstream_called.set()

        def log_message(self, *_args):
            pass

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), UpstreamHandler)
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    upstream_thread.start()

    lease = CredentialLease(
        execution_id=execution_id,
        harness_id="frankenstein",
        credentials={LOCAL_MODEL_CREDENTIAL_ID: CredentialValue(upstream_key)},
        allowed_credential_ids=frozenset({LOCAL_MODEL_CREDENTIAL_ID}),
    )
    gateway = LocalModelInferenceGatewayHandler(
        lease=lease,
        audit_storage=CredentialAuditStorage(
            tmp_path / "native-wrapper-audit",
            scope="user-global",
        ),
        execution_id=execution_id,
        target_harness="hermes",
        task_id="native-wrapper-task",
        attempt_id="native-wrapper-attempt",
        upstream_port=upstream.server_port,
        timeout_seconds=10,
    )

    harness_source = r"""
import json
import os
import urllib.request

url = os.environ["FRANKENSTEIN_LOCAL_MODEL_BASE_URL"].rstrip("/") + "/chat/completions"
request = urllib.request.Request(
    url,
    data=b'{"model":"local","messages":[]}',
    headers={
        "Authorization": "Bearer " + os.environ["FRANKENSTEIN_LOCAL_MODEL_API_KEY"],
        "Content-Type": "application/json",
        "Accept": "application/json",
    },
    method="POST",
)
with urllib.request.urlopen(request, timeout=10) as response:
    print(json.dumps({"status": response.status, "body": response.read().decode("utf-8")}))
"""
    wrapper_command = [
        sys.executable,
        "-m",
        "integrations.windows_inference_harness_wrapper",
        "--",
        sys.executable,
        "-c",
        harness_source,
    ]
    child = WindowsAppContainerChildProcess.create_suspended(
        wrapper_command,
        cwd=tmp_path,
        environment={
            **_environment(),
            "FRANKENSTEIN_INFERENCE_PIPE": (
                rf"\\.\pipe\frankenstein-inference-{execution_id}"
            ),
            "FRANKENSTEIN_INFERENCE_HTTP_TOKEN": bridge_token,
            "FRANKENSTEIN_HARNESS_ID": "hermes",
            "FRANKENSTEIN_TASK_ID": task_id,
        },
        execution_id=execution_id,
        task_id=task_id,
    )
    received = []
    errors = []
    listening = threading.Event()
    server = None

    def on_frame(frame):
        received.append(frame)
        gateway.handle_frame(frame, server.send_frame)

    server = WindowsInferencePipeServer(
        endpoint_id=execution_id,
        user_sid=user_sid,
        package_sid=child.package_sid,
        job_handle=child.job_handle,
        on_frame=on_frame,
    )

    def serve():
        try:
            server.serve(on_listening=listening.set)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        assert listening.wait(5), "inference named pipe did not become ready"
        child.resume()
        assert child.wait(30) == 0
        assert upstream_called.wait(5)
        output = child.stdout.read().decode("utf-8", errors="replace")
        result = json.loads(output.strip())
        assert result == {"status": 200, "body": response_body.decode("utf-8")}
        assert captured["path"] == "/v1/chat/completions"
        assert captured["authorization"] == f"Bearer {upstream_key}"
        assert captured["body"] == request_body
        assert server.authenticated_client_pid == child.pid
        assert [frame.kind for frame in received] == [
            FrameKind.REQUEST_START,
            FrameKind.REQUEST_DATA,
            FrameKind.REQUEST_END,
        ]
        metadata = json.loads(received[0].payload.decode("utf-8"))
        assert "authorization" not in metadata["headers"]
        frame_dump = repr(received)
        assert bridge_token not in frame_dump
        assert upstream_key not in frame_dump
        assert upstream_key not in repr(gateway)
    finally:
        server.cancel()
        thread.join(timeout=5)
        child.close()
        WindowsAppContainerProfile.delete_for_task(task_id)
        gateway.close()
        upstream.shutdown()
        upstream.server_close()
        upstream_thread.join(timeout=2)

    assert not thread.is_alive()
    assert errors == []
