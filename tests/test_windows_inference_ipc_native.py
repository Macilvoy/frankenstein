from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid
from pathlib import Path

import pytest

from core.inference_ipc_protocol import FrameKind, InferenceFrame
from integrations.windows_appcontainer_child import WindowsAppContainerChildProcess
from integrations.windows_broker_ipc import WindowsBrokerIpcError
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
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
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
