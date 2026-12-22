import base64

import pytest

from integrations.windows_process_supervision import SupervisorRequest
from integrations.windows_supervisor_ipc import (
    SupervisorIpcError,
    WindowsSupervisorPipeClient,
    WindowsSupervisorPipeServer,
)


USER_SID = "S-1-5-21-100-200-300-1001"
CAPABILITY = b"c" * 32
CAPABILITY_TEXT = base64.urlsafe_b64encode(CAPABILITY).rstrip(b"=").decode("ascii")
PIPE_ID = "a" * 32


def request(**changes):
    values = {
        "request_id": "1" * 32,
        "execution_id": "execution-1",
        "capability": CAPABILITY_TEXT,
        "operation": "status",
    }
    values.update(changes)
    return SupervisorRequest(**values)


class FakeServerApi:
    def __init__(self, *, sid=USER_SID, raw=None):
        self.sid = sid
        self.raw = raw if raw is not None else request().to_json()
        self.closed = []
        self.disconnected = []
        self.written = []
        self.created = None

    def create_server(self, name, sid):
        self.created = (name, sid)
        return 17

    def connect(self, handle):
        assert handle == 17

    def client_identity(self, handle):
        assert handle == 17
        return 1234, self.sid

    def read_message(self, handle):
        assert handle == 17
        return self.raw

    def write_message(self, handle, payload):
        assert handle == 17
        self.written.append(payload)

    def disconnect(self, handle):
        self.disconnected.append(handle)

    def close(self, handle):
        self.closed.append(handle)


def server(api, *, capability=CAPABILITY, execution_id="execution-1"):
    return WindowsSupervisorPipeServer(
        endpoint_id=PIPE_ID,
        user_sid=USER_SID,
        execution_id=execution_id,
        capability=capability,
        api=api,
    )


def test_server_authenticates_user_execution_and_capability_before_dispatch():
    api = FakeServerApi()
    seen = []
    server(api).serve_once(lambda value: seen.append(value) or b'{"ok":true}')

    assert len(seen) == 1
    assert seen[0] == request()
    assert api.created == (rf"\\.\pipe\frankenstein-supervisor-{PIPE_ID}", USER_SID)
    assert api.written == [b'{"ok":true}']
    assert api.disconnected == [17]
    assert api.closed == [17]


@pytest.mark.parametrize(
    ("api", "capability", "execution_id", "message"),
    [
        (FakeServerApi(sid="S-1-5-21-9-9-9-9"), CAPABILITY, "execution-1", "another user"),
        (FakeServerApi(), b"x" * 32, "execution-1", "capability"),
        (FakeServerApi(raw=request(execution_id="execution-2").to_json()), CAPABILITY, "execution-1", "different execution"),
        (FakeServerApi(raw=b'{"version":1,"version":1}'), CAPABILITY, "execution-1", "duplicate"),
    ],
)
def test_server_rejects_unauthorized_or_malformed_request(api, capability, execution_id, message):
    called = []
    with pytest.raises((SupervisorIpcError, ValueError), match=message):
        server(api, capability=capability, execution_id=execution_id).serve_once(
            lambda value: called.append(value) or b"{}"
        )
    assert called == []
    assert api.closed == [17]


def test_server_closes_handle_even_if_disconnect_fails():
    class BrokenDisconnect(FakeServerApi):
        def disconnect(self, handle):
            raise RuntimeError("disconnect failed")

    api = BrokenDisconnect()
    with pytest.raises(RuntimeError, match="disconnect failed"):
        server(api).serve_once(lambda value: b"{}")
    assert api.closed == [17]


def test_client_sends_strict_request_and_closes_pipe():
    class FakeClientApi:
        def __init__(self):
            self.sent = []
            self.closed = []

        def connect_client(self, name):
            self.name = name
            return 23

        def write_message(self, handle, payload):
            self.sent.append((handle, payload))

        def read_message(self, handle):
            return b'{"state":"running"}'

        def close(self, handle):
            self.closed.append(handle)

    api = FakeClientApi()
    pipe_name = rf"\\.\pipe\frankenstein-supervisor-{PIPE_ID}"
    result = WindowsSupervisorPipeClient(pipe_name, api=api).request(request())
    assert result == b'{"state":"running"}'
    assert api.name == pipe_name
    assert api.sent == [(23, request().to_json())]
    assert api.closed == [23]


@pytest.mark.parametrize("pipe_name", [
    r"\\.\pipe\other-service",
    r"\\server\pipe\frankenstein-supervisor-" + PIPE_ID,
    "not-a-pipe",
])
def test_client_rejects_pipe_outside_private_namespace(pipe_name):
    with pytest.raises(SupervisorIpcError, match="namespace"):
        WindowsSupervisorPipeClient(pipe_name, api=object())


@pytest.mark.parametrize(
    "changes",
    [
        {"endpoint_id": "../escape"},
        {"user_sid": "not-a-sid"},
        {"capability": b"short"},
    ],
)
def test_server_rejects_invalid_endpoint_identity_or_capability(changes):
    values = {
        "endpoint_id": PIPE_ID,
        "user_sid": USER_SID,
        "execution_id": "execution-1",
        "capability": CAPABILITY,
        "api": FakeServerApi(),
    }
    values.update(changes)
    with pytest.raises(SupervisorIpcError):
        WindowsSupervisorPipeServer(**values)
