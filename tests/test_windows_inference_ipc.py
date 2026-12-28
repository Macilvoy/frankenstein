from __future__ import annotations

import os
import threading
from uuid import uuid4

import pytest

from core.inference_ipc_protocol import FrameKind, InferenceFrame
from integrations.windows_broker_ipc import WindowsBrokerIpcError
from integrations.windows_inference_ipc import (
    WindowsInferenceIpcError,
    WindowsInferencePeerDisconnected,
    WindowsInferencePipeClient,
    WindowsInferencePipeServer,
)


USER_SID = "S-1-5-21-100-200-300-1001"
PACKAGE_SID = "S-1-15-2-100-200-300-400"
JOB_HANDLE = 91
ENDPOINT_ID = "b" * 32


def _frame(kind, stream_id, payload=b""):
    if kind in (FrameKind.REQUEST_START, FrameKind.RESPONSE_START, FrameKind.ERROR) and not payload:
        payload = b"{}"
    return InferenceFrame(kind, stream_id, payload)


class FakeServerApi:
    def __init__(self, frames=(), *, pid=4321, auth_error=None):
        self.frames = list(frames)
        self.pid = pid
        self.auth_error = auth_error
        self.events = []
        self.writes = []
        self.closed = []
        self.disconnected = []

    def create_server(self, name, user_sid, package_sid):
        self.events.append("create")
        self.created = (name, user_sid, package_sid)
        return 17

    def connect(self, handle):
        self.events.append("connect")

    def authenticate_client(self, handle, *, expected_user_sid, expected_package_sid, job_handle):
        self.events.append("authenticate")
        assert expected_user_sid == USER_SID
        assert expected_package_sid == PACKAGE_SID
        assert job_handle == JOB_HANDLE
        if self.auth_error:
            raise self.auth_error
        return self.pid

    def read_frame(self, handle):
        self.events.append("read")
        if not self.frames:
            raise WindowsInferenceIpcError("peer disconnected")
        return self.frames.pop(0)

    def write_frame(self, handle, frame):
        self.events.append("write")
        self.writes.append(frame)

    def disconnect(self, handle):
        self.disconnected.append(handle)

    def close(self, handle):
        self.closed.append(handle)


def make_server(api, callback):
    return WindowsInferencePipeServer(
        endpoint_id=ENDPOINT_ID,
        user_sid=USER_SID,
        package_sid=PACKAGE_SID,
        job_handle=JOB_HANDLE,
        on_frame=callback,
        api=api,
    )


def test_server_authenticates_before_read_and_supports_streaming_response():
    stream_id = uuid4()
    api = FakeServerApi([
        _frame(FrameKind.REQUEST_START, stream_id),
        _frame(FrameKind.REQUEST_DATA, stream_id, b"prompt"),
        _frame(FrameKind.REQUEST_END, stream_id),
    ])
    received = []
    server = None

    def on_frame(frame):
        received.append(frame)
        if frame.kind is FrameKind.REQUEST_END:
            server.send_frame(_frame(FrameKind.RESPONSE_START, stream_id))
            server.send_frame(_frame(FrameKind.RESPONSE_DATA, stream_id, b"completion"))
            server.send_frame(_frame(FrameKind.RESPONSE_END, stream_id))

    server = make_server(api, on_frame)
    with pytest.raises(WindowsInferenceIpcError, match="disconnected"):
        server.serve()

    assert server.authenticated_client_pid == 4321
    assert api.created == (
        rf"\\.\pipe\frankenstein-inference-{ENDPOINT_ID}",
        USER_SID,
        PACKAGE_SID,
    )
    assert api.events.index("authenticate") < api.events.index("read")
    assert received == [
        _frame(FrameKind.REQUEST_START, stream_id),
        _frame(FrameKind.REQUEST_DATA, stream_id, b"prompt"),
        _frame(FrameKind.REQUEST_END, stream_id),
    ]
    assert [frame.kind for frame in api.writes] == [
        FrameKind.RESPONSE_START, FrameKind.RESPONSE_DATA, FrameKind.RESPONSE_END,
    ]
    assert api.disconnected == [17]
    assert api.closed == [17]


def test_wrong_peer_is_rejected_before_any_inference_frame_is_read():
    api = FakeServerApi(
        [_frame(FrameKind.REQUEST_START, uuid4())],
        auth_error=WindowsBrokerIpcError("wrong AppContainer"),
    )
    received = []
    server = make_server(api, received.append)

    with pytest.raises(WindowsBrokerIpcError, match="wrong AppContainer"):
        server.serve()

    assert "read" not in api.events
    assert received == []
    assert api.disconnected == [17]
    assert api.closed == [17]


@pytest.mark.parametrize("pid", [0, -1, True, "4321"])
def test_invalid_authenticated_client_pid_fails_before_read(pid):
    api = FakeServerApi([_frame(FrameKind.REQUEST_START, uuid4())], pid=pid)
    server = make_server(api, lambda _frame: None)

    with pytest.raises(WindowsInferenceIpcError, match="PID"):
        server.serve()

    assert "read" not in api.events
    assert api.closed == [17]


def test_server_rejects_response_frames_from_harness():
    stream_id = uuid4()
    api = FakeServerApi([_frame(FrameKind.RESPONSE_START, stream_id)])
    server = make_server(api, lambda _frame: pytest.fail("invalid frame dispatched"))

    with pytest.raises(WindowsInferenceIpcError, match="direction"):
        server.serve()

    assert api.events.index("authenticate") < api.events.index("read")
    assert api.closed == [17]


def test_server_rejects_stream_replay_and_invalid_order():
    stream_id = uuid4()
    api = FakeServerApi([
        _frame(FrameKind.REQUEST_START, stream_id),
        _frame(FrameKind.REQUEST_END, stream_id),
        _frame(FrameKind.REQUEST_START, stream_id),
    ])
    server = make_server(api, lambda _frame: None)

    with pytest.raises(WindowsInferenceIpcError, match="already used"):
        server.serve()

    assert api.closed == [17]


def test_server_cancellation_unblocks_connect_and_closes_endpoint():
    class BlockingApi(FakeServerApi):
        def __init__(self):
            super().__init__()
            self.cancelled = threading.Event()

        def connect(self, handle):
            self.cancelled.wait(5)
            raise WindowsBrokerIpcError("connect cancelled")

        def cancel_synchronous_io(self, thread_id):
            assert type(thread_id) is int and thread_id > 0
            self.cancelled.set()

    api = BlockingApi()
    server = make_server(api, lambda _frame: None)
    listening = threading.Event()
    failures = []

    def serve():
        try:
            server.serve(on_listening=listening.set)
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=serve)
    thread.start()
    assert listening.wait(2)
    server.cancel()
    thread.join(2)

    assert not thread.is_alive()
    assert failures == []
    assert api.closed == [17]
    assert api.disconnected == []


def test_client_uses_separate_read_and_write_locks_and_validates_direction():
    stream_id = uuid4()
    response = _frame(FrameKind.RESPONSE_DATA, stream_id, b"chunk")

    class ClientApi:
        def __init__(self):
            self.writes = []
            self.closed = []

        def connect_client(self, pipe_name):
            self.pipe_name = pipe_name
            return 23

        def write_frame(self, handle, frame):
            self.writes.append(frame)

        def read_frame(self, handle):
            return response

        def close(self, handle):
            self.closed.append(handle)

    api = ClientApi()
    client = WindowsInferencePipeClient(
        rf"\\.\pipe\frankenstein-inference-{ENDPOINT_ID}", api=api,
    )
    client.connect()
    request = _frame(FrameKind.REQUEST_DATA, stream_id, b"prompt")
    client.send_frame(request)
    assert client.receive_frame() == response
    assert api.writes == [request]
    client.close()
    assert api.closed == [23]


def test_client_rejects_wrong_pipe_namespace_and_frame_direction():
    with pytest.raises(WindowsInferenceIpcError, match="namespace"):
        WindowsInferencePipeClient(r"\\.\pipe\other-" + ENDPOINT_ID, api=object())

    client = WindowsInferencePipeClient(
        rf"\\.\pipe\frankenstein-inference-{ENDPOINT_ID}", api=object(),
    )
    with pytest.raises(WindowsInferenceIpcError, match="direction"):
        client.send_frame(_frame(FrameKind.RESPONSE_END, uuid4()))


@pytest.mark.skipif(os.name != "nt", reason="native Windows inference pipe API")
def test_native_inference_pipe_api_is_only_constructible_on_windows():
    from integrations.windows_inference_ipc import WindowsInferencePipeApi

    assert WindowsInferencePipeApi()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("max_active_streams", 0),
        ("max_active_streams", True),
        ("max_seen_streams", 65537),
        ("max_request_bytes", 0),
        ("max_response_bytes", -1),
    ],
)
def test_server_rejects_unsafe_stream_limits(name, value):
    options = {
        "endpoint_id": ENDPOINT_ID,
        "user_sid": USER_SID,
        "package_sid": PACKAGE_SID,
        "job_handle": JOB_HANDLE,
        "on_frame": lambda _frame: None,
        "api": object(),
    }
    options[name] = value
    with pytest.raises(ValueError):
        WindowsInferencePipeServer(**options)



def test_authenticated_peer_disconnect_closes_server_gracefully():
    class DisconnectedApi(FakeServerApi):
        def read_frame(self, handle):
            raise WindowsInferencePeerDisconnected("peer closed")

    api = DisconnectedApi()
    server = make_server(api, lambda _frame: None)
    server.serve()

    assert api.disconnected == [17]
    assert api.closed == [17]
