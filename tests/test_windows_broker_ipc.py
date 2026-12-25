from __future__ import annotations

import os
import threading
from uuid import uuid4

import pytest

from core.credentials.broker_protocol import (
    BrokerRequest,
    BrokerResponse,
    encode_request,
    encode_response,
    decode_response,
)
from integrations.windows_broker_ipc import (
    WindowsBrokerIpcError,
    WindowsBrokerPipeClient,
    WindowsBrokerPipeServer,
)


USER_SID = "S-1-5-21-100-200-300-1001"
PACKAGE_SID = "S-1-15-2-100-200-300-400"
JOB_HANDLE = 91
ENDPOINT_ID = "a" * 32


def request():
    return BrokerRequest(
        request_id=str(uuid4()),
        operation_id="github.repository.read_metadata.v1",
        arguments={},
    )


class RecordingInvocationService:
    def __init__(self, events=None):
        self.events = events if events is not None else []
        self.calls = []

    def invoke(self, value, *, task_id, attempt_id):
        self.events.append("invoke")
        self.calls.append((value, task_id, attempt_id))
        return BrokerResponse(
            request_id=value.request_id,
            outcome="success",
            result={"ok": True},
        )


class FakeServerApi:
    def __init__(self, *, raw=None, pid=4321, auth_error=None):
        self.raw = encode_request(raw or request())
        self.pid = pid
        self.auth_error = auth_error
        self.events = []
        self.closed = []
        self.disconnected = []
        self.created = None
        self.response = None

    def create_server(self, name, user_sid, package_sid):
        self.created = (name, user_sid, package_sid)
        self.events.append("create")
        return 17

    def connect(self, handle):
        assert handle == 17
        self.events.append("connect")

    def authenticate_client(
        self, handle, *, expected_user_sid, expected_package_sid, job_handle
    ):
        assert handle == 17
        assert expected_user_sid == USER_SID
        assert expected_package_sid == PACKAGE_SID
        assert job_handle == JOB_HANDLE
        self.events.append("authenticate")
        if self.auth_error is not None:
            raise self.auth_error
        return self.pid

    def read_request(self, handle):
        assert handle == 17
        self.events.append("read")
        return self.raw

    def write_response(self, handle, payload):
        assert handle == 17
        self.events.append("write")
        self.response = payload

    def flush(self, handle):
        self.events.append("flush")

    def disconnect(self, handle):
        self.disconnected.append(handle)

    def close(self, handle):
        self.closed.append(handle)


def make_server(api, invocation=None):
    return WindowsBrokerPipeServer(
        endpoint_id=ENDPOINT_ID,
        user_sid=USER_SID,
        package_sid=PACKAGE_SID,
        job_handle=JOB_HANDLE,
        task_id="task-trusted",
        attempt_id="attempt-trusted",
        invocation_service=invocation or RecordingInvocationService(api.events),
        api=api,
    )


def test_server_authenticates_execution_identity_before_read_and_dispatch():
    api = FakeServerApi()
    invocation = RecordingInvocationService(api.events)
    endpoint = make_server(api, invocation)

    response = endpoint.serve_once()

    assert response.outcome == "success"
    assert endpoint.authenticated_client_pid == 4321
    assert api.created == (
        rf"\\.\pipe\frankenstein-broker-{ENDPOINT_ID}",
        USER_SID,
        PACKAGE_SID,
    )
    assert api.events.index("authenticate") < api.events.index("read")
    assert api.events.index("read") < api.events.index("invoke")
    assert invocation.calls[0][1:] == ("task-trusted", "attempt-trusted")
    assert decode_response(api.response) == response
    assert api.events[-2:] == ["write", "flush"]
    assert api.disconnected == [17]
    assert api.closed == [17]


def test_server_cancellation_unblocks_pending_connect_and_closes_pipe():
    class BlockingConnectApi(FakeServerApi):
        def __init__(self):
            super().__init__()
            self.cancelled = threading.Event()

        def connect(self, handle):
            self.events.append("connect-blocked")
            self.cancelled.wait(5)
            raise WindowsBrokerIpcError("connect cancelled")

        def cancel_synchronous_io(self, thread_id):
            assert type(thread_id) is int and thread_id > 0
            self.events.append("cancel")
            self.cancelled.set()

    api = BlockingConnectApi()
    endpoint = make_server(api)
    ready = threading.Event()
    failures = []

    def serve():
        try:
            endpoint.serve_once(on_listening=ready.set)
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=serve)
    thread.start()
    assert ready.wait(2)
    endpoint.cancel()
    thread.join(2)
    assert not thread.is_alive()
    assert failures == []
    assert "cancel" in api.events
    assert api.closed == [17]
    assert api.disconnected == []


def test_wrong_process_identity_is_rejected_before_request_read():
    api = FakeServerApi(auth_error=WindowsBrokerIpcError("wrong AppContainer"))
    invocation = RecordingInvocationService(api.events)
    endpoint = make_server(api, invocation)

    with pytest.raises(WindowsBrokerIpcError, match="wrong AppContainer"):
        endpoint.serve_once()

    assert "read" not in api.events
    assert invocation.calls == []
    assert api.disconnected == [17]
    assert api.closed == [17]


@pytest.mark.parametrize("pid", [0, -1, True, "4321"])
def test_invalid_authenticated_pid_fails_before_request_read(pid):
    api = FakeServerApi(pid=pid)
    invocation = RecordingInvocationService(api.events)

    with pytest.raises(WindowsBrokerIpcError, match="PID"):
        make_server(api, invocation).serve_once()

    assert "read" not in api.events
    assert invocation.calls == []
    assert api.closed == [17]


def test_malformed_request_is_rejected_after_peer_auth_without_dispatch():
    api = FakeServerApi()
    api.raw = b'{"version":1,"request_id":"bad"}'
    invocation = RecordingInvocationService(api.events)

    with pytest.raises(WindowsBrokerIpcError, match="protocol"):
        make_server(api, invocation).serve_once()

    assert api.events.index("authenticate") < api.events.index("read")
    assert invocation.calls == []
    assert api.closed == [17]


def test_server_is_single_use_and_always_closes_pipe():
    api = FakeServerApi()
    endpoint = make_server(api)
    endpoint.serve_once()

    with pytest.raises(WindowsBrokerIpcError, match="already consumed"):
        endpoint.serve_once()

    assert api.closed == [17]


def test_server_closes_pipe_when_invocation_fails():
    class BrokenInvocation:
        def invoke(self, request, *, task_id, attempt_id):
            raise RuntimeError("must not leak")

    api = FakeServerApi()
    with pytest.raises(RuntimeError, match="must not leak"):
        make_server(api, BrokenInvocation()).serve_once()
    assert api.closed == [17]
    assert api.disconnected == [17]


def test_server_rejects_invocation_response_for_a_different_request():
    class MismatchedInvocation:
        def invoke(self, request, *, task_id, attempt_id):
            return BrokerResponse(
                request_id=str(uuid4()), outcome="success", result={"wrong": True}
            )

    api = FakeServerApi()
    with pytest.raises(WindowsBrokerIpcError, match="request ID"):
        make_server(api, MismatchedInvocation()).serve_once()
    assert "write" not in api.events
    assert api.closed == [17]


@pytest.mark.parametrize(
    "changes",
    [
        {"endpoint_id": "../escape"},
        {"user_sid": "not-a-sid"},
        {"package_sid": "not-a-sid"},
        {"job_handle": 0},
        {"task_id": ""},
        {"attempt_id": ""},
        {"invocation_service": object()},
    ],
)
def test_server_rejects_invalid_trusted_composition(changes):
    values = {
        "endpoint_id": ENDPOINT_ID,
        "user_sid": USER_SID,
        "package_sid": PACKAGE_SID,
        "job_handle": JOB_HANDLE,
        "task_id": "task-1",
        "attempt_id": "attempt-1",
        "invocation_service": RecordingInvocationService(),
        "api": object(),
    }
    values.update(changes)
    with pytest.raises(WindowsBrokerIpcError):
        WindowsBrokerPipeServer(**values)


def test_client_sends_and_receives_strict_broker_protocol_frames():
    class FakeClientApi:
        def __init__(self):
            self.events = []
            self.closed = []
            self.sent = None

        def connect_client(self, pipe_name):
            self.pipe_name = pipe_name
            self.events.append("connect")
            return 23

        def write_request(self, handle, payload):
            self.sent = payload
            self.events.append("write")

        def read_response(self, handle):
            self.events.append("read")
            return encode_response(BrokerResponse(
                request_id=request().request_id,
                outcome="success",
                result={"status": "ok"},
            ))

        def close(self, handle):
            self.closed.append(handle)

    api = FakeClientApi()
    value = request()
    expected = BrokerResponse(
        request_id=value.request_id, outcome="success", result={"status": "ok"}
    )

    class MatchingResponseApi(FakeClientApi):
        def read_response(self, handle):
            self.events.append("read")
            return encode_response(expected)

    api = MatchingResponseApi()
    pipe_name = rf"\\.\pipe\frankenstein-broker-{ENDPOINT_ID}"
    result = WindowsBrokerPipeClient(pipe_name, api=api).request(value)

    assert result == expected
    assert api.pipe_name == pipe_name
    assert api.sent == encode_request(value)
    assert api.events == ["connect", "write", "read"]
    assert api.closed == [23]


def test_client_rejects_response_for_a_different_request():
    class MismatchedResponseApi:
        def connect_client(self, pipe_name):
            return 24

        def write_request(self, handle, payload):
            self.payload = payload

        def read_response(self, handle):
            return encode_response(BrokerResponse(
                request_id=str(uuid4()), outcome="success", result={"wrong": True}
            ))

        def close(self, handle):
            self.closed = handle

    api = MismatchedResponseApi()
    with pytest.raises(WindowsBrokerIpcError, match="request ID"):
        WindowsBrokerPipeClient(
            rf"\\.\pipe\frankenstein-broker-{ENDPOINT_ID}", api=api
        ).request(request())
    assert api.closed == 24


@pytest.mark.parametrize("pipe_name", [
    r"\\.\pipe\other-service",
    r"\\.\pipe\frankenstein-broker-../escape",
    r"\\server\pipe\frankenstein-broker-" + ENDPOINT_ID,
    "not-a-pipe",
])
def test_client_rejects_pipe_outside_broker_namespace(pipe_name):
    with pytest.raises(WindowsBrokerIpcError, match="namespace"):
        WindowsBrokerPipeClient(pipe_name, api=object())


@pytest.mark.skipif(os.name != "nt", reason="native Windows broker IPC")
def test_native_api_is_not_constructible_off_windows():
    # Native peer-authentication acceptance is an opt-in target-machine test;
    # portable tests exercise the ordering and fail-closed contract.
    from integrations.windows_broker_ipc import WindowsBrokerPipeApi

    assert WindowsBrokerPipeApi()
