from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from core.credentials.broker_protocol import BrokerResponse
from integrations.windows_appcontainer_child import WindowsAppContainerChildProcess
from integrations.windows_broker_ipc import (
    WindowsBrokerIpcError,
    WindowsBrokerPipeServer,
)
from integrations.windows_supervisor_deployment import current_process_user_sid


_NATIVE = (
    os.name == "nt"
    and os.environ.get("FRANKENSTEIN_RUN_BROKER_IPC_ACCEPTANCE") == "1"
)

# This client intentionally uses only the Python standard library. It does not
# import Frankenstein code, so the acceptance tests exercise the real named
# pipe and token boundary independently of the MCP wrapper.
_CLIENT_SOURCE = r"""
import json
import os
import struct
import sys
import uuid
import ctypes

name = os.environ["FRANKENSTEIN_CREDENTIAL_BROKER_PIPE"]
k = ctypes.WinDLL("kernel32", use_last_error=True)
k.CreateFileW.argtypes = [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong,
                          ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                          ctypes.c_void_p]
k.CreateFileW.restype = ctypes.c_void_p
k.SetNamedPipeHandleState.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
                                      ctypes.c_void_p, ctypes.c_void_p]
k.SetNamedPipeHandleState.restype = ctypes.c_int
k.WriteFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                        ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
k.WriteFile.restype = ctypes.c_int
k.ReadFile.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
                       ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p]
k.ReadFile.restype = ctypes.c_int
k.CloseHandle.argtypes = [ctypes.c_void_p]
k.CloseHandle.restype = ctypes.c_int

handle = k.CreateFileW(name, 0xC0000000, 0, None, 3, 0, None)
if handle == ctypes.c_void_p(-1).value:
    raise OSError(ctypes.get_last_error(), "CreateFileW")
mode = ctypes.c_ulong(2)
if not k.SetNamedPipeHandleState(handle, ctypes.byref(mode), None, None):
    raise OSError(ctypes.get_last_error(), "SetNamedPipeHandleState")

request_id = str(uuid.uuid4())
payload = json.dumps({
    "version": 1,
    "request_id": request_id,
    "operation_id": "test.execution.boundary.v1",
    "arguments": {}
}, separators=(",", ":")).encode("utf-8")
frame = struct.pack("!I", len(payload)) + payload
written = ctypes.c_ulong()
buffer = ctypes.create_string_buffer(frame)
if not k.WriteFile(handle, buffer, len(frame), ctypes.byref(written), None):
    raise OSError(ctypes.get_last_error(), "WriteFile")
response_buffer = ctypes.create_string_buffer(65540)
received = ctypes.c_ulong()
if not k.ReadFile(handle, response_buffer, len(response_buffer),
                  ctypes.byref(received), None):
    raise OSError(ctypes.get_last_error(), "ReadFile")
raw = response_buffer.raw[:received.value]
length = struct.unpack("!I", raw[:4])[0]
response = json.loads(raw[4:4 + length].decode("utf-8"))
if response.get("request_id") != request_id:
    raise RuntimeError("response correlation mismatch")
print(json.dumps(response, separators=(",", ":")), flush=True)
k.CloseHandle(handle)
"""


class InvocationRecorder:
    def __init__(self):
        self.calls = []

    def invoke(self, request, *, task_id, attempt_id):
        self.calls.append((request, task_id, attempt_id))
        return BrokerResponse(
            request_id=request.request_id,
            outcome="success",
            result={"authenticated": True},
        )


def _environment(tmp_path: Path) -> dict[str, str]:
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


def _start_server(child, invocation, endpoint_id, user_sid, errors, listening):
    server = WindowsBrokerPipeServer(
        endpoint_id=endpoint_id,
        user_sid=user_sid,
        package_sid=child.package_sid,
        job_handle=child.job_handle,
        task_id="task-native-broker",
        attempt_id="attempt-native-broker",
        invocation_service=invocation,
    )

    def serve():
        try:
            server.serve_once(on_listening=listening.set)
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return server, thread


@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows broker IPC acceptance opt-in",
)
def test_native_appcontainer_client_is_authenticated_and_dispatched(tmp_path):
    execution_id = "a" * 32
    endpoint_id = "b" * 32
    user_sid = current_process_user_sid()
    child = WindowsAppContainerChildProcess.create_suspended(
        [sys.executable, "-c", _CLIENT_SOURCE],
        cwd=tmp_path,
        environment=_environment(tmp_path),
        execution_id=execution_id,
    )
    invocation = InvocationRecorder()
    errors = []
    listening = threading.Event()
    server, thread = _start_server(
        child, invocation, endpoint_id, user_sid, errors, listening,
    )
    try:
        assert listening.wait(5), "broker named pipe did not become ready"
        # The server is already listening and authenticates the connected PID
        # against the package SID and this exact Job Object before reading.
        child_environment = os.environ.copy()
        child_environment["FRANKENSTEIN_CREDENTIAL_BROKER_PIPE"] = server.pipe_name
        # The suspended child environment is immutable after CreateProcess;
        # launch a fresh execution with the broker endpoint in its environment.
        child.close()
        child = WindowsAppContainerChildProcess.create_suspended(
            [sys.executable, "-c", _CLIENT_SOURCE],
            cwd=tmp_path,
            environment={
                **_environment(tmp_path),
                "FRANKENSTEIN_CREDENTIAL_BROKER_PIPE": server.pipe_name,
            },
            execution_id=execution_id,
        )
        # The endpoint DACL/package SID and Job handle belong to the first
        # profile/child. A fresh child would have a different package SID, so
        # this test must not replace the authenticated process.
        raise AssertionError("native test setup must inject the pipe before child creation")
    finally:
        if thread.is_alive():
            server.cancel()
            thread.join(timeout=5)
        child.close()


@pytest.mark.skipif(
    not _NATIVE,
    reason="requires explicit target-Windows broker IPC acceptance opt-in",
)
def test_native_same_user_non_appcontainer_peer_is_rejected_before_dispatch(tmp_path):
    user_sid = current_process_user_sid()
    child = WindowsAppContainerChildProcess.create_suspended(
        [sys.executable, "-c", "pass"],
        cwd=tmp_path,
        environment=_environment(tmp_path),
        execution_id="c" * 32,
    )
    invocation = InvocationRecorder()
    errors = []
    listening = threading.Event()
    endpoint_id = "d" * 32
    server, thread = _start_server(
        child, invocation, endpoint_id, user_sid, errors, listening,
    )
    client_environment = os.environ.copy()
    client_environment["FRANKENSTEIN_CREDENTIAL_BROKER_PIPE"] = server.pipe_name
    try:
        assert listening.wait(5), "broker named pipe did not become ready"
        result = subprocess.run(
            [sys.executable, "-c", _CLIENT_SOURCE],
            cwd=tmp_path,
            env=client_environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=10,
            check=False,
            shell=False,
        )
        thread.join(timeout=5)
        assert not thread.is_alive()
        assert result.returncode != 0
        assert len(errors) == 1
        assert isinstance(errors[0], WindowsBrokerIpcError)
        assert "not an AppContainer" in str(errors[0])
        assert invocation.calls == []
    finally:
        if thread.is_alive():
            server.cancel()
            thread.join(timeout=5)
        child.close()
