import base64
import os
import threading

import pytest

from integrations.windows_process_supervision import SupervisorRequest
from integrations.windows_supervisor_ipc import (
    SupervisorIpcError,
    SupervisorClientDisconnected,
    WindowsSupervisorPipeClient,
    WindowsSupervisorPipeServer,
    WindowsSupervisorPipeService,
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
    endpoint = server(api)
    seen = []
    endpoint.serve_once(lambda value: seen.append(value) or b'{"ok":true}')

    assert len(seen) == 1
    assert seen[0] == request()
    assert endpoint.authenticated_client_pid == 1234
    assert api.created == (rf"\\.\pipe\frankenstein-supervisor-{PIPE_ID}", USER_SID)
    assert api.written == [b'{"ok":true}']
    assert api.disconnected == [17]
    assert api.closed == [17]
    with pytest.raises(SupervisorIpcError, match="already consumed"):
        endpoint.serve_once(lambda value: b"{}")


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
    r"\\.\pipe\frankenstein-supervisor-../escape",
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



@pytest.mark.skipif(
    os.name != "nt" or os.environ.get("FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_IPC_TESTS") != "1",
    reason="opt-in native Windows named-pipe authentication verification",
)
def test_opt_in_native_windows_named_pipe_round_trip_and_peer_authentication():
    import win32api
    import win32security

    from integrations.windows_supervisor_ipc import (
        WindowsNamedPipeApi,
        WindowsSupervisorPipeClient,
    )

    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), 0x0008,
    )
    try:
        user_sid = win32security.ConvertSidToStringSid(
            win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        )
    finally:
        token.Close()

    ready = threading.Event()
    native_api = WindowsNamedPipeApi()

    class ReadyApi:
        def create_server(self, pipe_name, sid):
            handle = native_api.create_server(pipe_name, sid)
            ready.set()
            return handle

        def __getattr__(self, name):
            return getattr(native_api, name)

    capability = b"n" * 32
    endpoint_id = "b" * 32
    endpoint = WindowsSupervisorPipeServer(
        endpoint_id=endpoint_id,
        user_sid=user_sid,
        execution_id="native-execution",
        capability=capability,
        api=ReadyApi(),
    )
    errors = []

    def serve():
        try:
            endpoint.serve_once(lambda value: b'{"status":"authenticated"}')
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    assert ready.wait(5), "named-pipe server did not create its endpoint"

    client = WindowsSupervisorPipeClient(endpoint.pipe_name, api=native_api)
    try:
        result = client.request(SupervisorRequest(
            request_id="2" * 32,
            execution_id="native-execution",
            capability=base64.urlsafe_b64encode(capability).rstrip(b"=").decode("ascii"),
            operation="status",
        ))
    except BaseException as exc:
        thread.join(5)
        if errors:
            raise AssertionError(
                f"named-pipe server failed before completing response: {errors[0]!r}"
            ) from errors[0]
        raise
    thread.join(5)

    assert result == b'{"status":"authenticated"}'
    assert not thread.is_alive(), "named-pipe server did not finish the request"
    assert errors == []


def test_pipe_service_accepts_reconnects_until_terminal_acknowledgement():
    operations = ["status", "read_output", "ack_terminal"]
    apis = [
        FakeServerApi(raw=request(
            request_id=str(index + 3) * 32,
            operation=operation,
            **({"after_sequence": 0, "max_bytes": 1024} if operation == "read_output" else {}),
        ).to_json())
        for index, operation in enumerate(operations)
    ]
    created = []
    acknowledged = False
    handled = []

    def api_factory():
        api = apis[len(created)]
        created.append(api)
        return api

    def handler(value):
        nonlocal acknowledged
        handled.append(value.operation)
        if value.operation == "ack_terminal":
            acknowledged = True
            return b'{"acknowledged":true}'
        return b'{"state":"running"}'

    service = WindowsSupervisorPipeService(
        endpoint_id=PIPE_ID,
        user_sid=USER_SID,
        execution_id="execution-1",
        capability=CAPABILITY,
        api_factory=api_factory,
    )
    assert service.serve(
        handler, terminal_acknowledged=lambda: acknowledged
    ) == 3
    assert service.ready_event.is_set()
    assert handled == operations
    assert len(created) == 3
    assert all(api.closed == [17] for api in apis)
    assert all(api.disconnected == [17] for api in apis)


def test_pipe_service_rejects_non_callable_lifecycle_callbacks():
    service = WindowsSupervisorPipeService(
        endpoint_id=PIPE_ID,
        user_sid=USER_SID,
        execution_id="execution-1",
        capability=CAPABILITY,
        api_factory=lambda: FakeServerApi(),
    )
    with pytest.raises(TypeError, match="callable"):
        service.serve(None, terminal_acknowledged=lambda: False)



def test_pipe_service_recovers_when_client_disconnects_before_sending_request():
    class DisconnectedApi(FakeServerApi):
        def read_message(self, handle):
            raise SupervisorClientDisconnected("client disconnected before request")

    operations = ["status", "ack_terminal"]
    apis = [
        DisconnectedApi(),
        FakeServerApi(raw=request(request_id="4" * 32, operation="status").to_json()),
        FakeServerApi(raw=request(request_id="5" * 32, operation="ack_terminal").to_json()),
    ]
    created = []
    acknowledged = False
    handled = []

    def api_factory():
        api = apis[len(created)]
        created.append(api)
        return api

    def handler(value):
        nonlocal acknowledged
        handled.append(value.operation)
        if value.operation == "ack_terminal":
            acknowledged = True
        return b'{"ok":true}'

    service = WindowsSupervisorPipeService(
        endpoint_id=PIPE_ID,
        user_sid=USER_SID,
        execution_id="execution-1",
        capability=CAPABILITY,
        api_factory=api_factory,
    )
    assert service.serve(
        handler, terminal_acknowledged=lambda: acknowledged
    ) == 2
    assert handled == operations
    assert len(created) == 3
    assert all(api.closed == [17] for api in apis)
