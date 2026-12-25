from __future__ import annotations

import collections
import uuid

import pytest

from integrations.windows_supervisor_bootstrap import (
    SupervisorBootstrapError,
    SupervisorBootstrapReady,
    SupervisorBootstrapRequest,
)
from integrations.windows_supervisor_bootstrap_transport import (
    SupervisorBootstrapTransportError,
    WindowsSupervisorBootstrapChannel,
)


class FakePipeApi:
    def __init__(self):
        self.queues = {10: collections.deque(), 11: collections.deque()}
        self.closed = []

    def create_pair(self):
        # request_read, request_write, ready_read, ready_write
        return 1, 2, 3, 4

    def write(self, handle, payload):
        queue = self.queues[10 if handle == 2 else 11]
        count = min(3, len(payload))
        queue.extend(payload[:count])
        return count

    def read(self, handle, size):
        queue = self.queues[10 if handle == 1 else 11]
        count = min(size, 2, len(queue))
        return bytes(queue.popleft() for _ in range(count))

    def close(self, handle):
        self.closed.append(handle)


def make_request():
    return SupervisorBootstrapRequest(
        nonce=str(uuid.uuid4()),
        parent_pid=1234,
        task_id="11111111-1111-4111-8111-111111111111",
        attempt_id="22222222-2222-4222-8222-222222222222",
        harness_id="hermes",
        worker_id="frankenstein-worker-01",
        root_id="worker-supervision-root",
        command=(r"C:\Tools\hermes.exe", "--version"),
        working_directory=r"C:\Projects\TrendScope",
        environment={"PATH": r"C:\Windows"},
        output_limit_bytes=1_000_000,
        redaction_profile="hermes-default",
        redaction_material={"token": "ephemeral"},
    )


def test_inherited_pipe_pair_transfers_request_and_nonce_bound_ready():
    api = FakePipeApi()
    parent, supervisor = WindowsSupervisorBootstrapChannel.create_pair(api=api)
    request = make_request()

    assert supervisor.inherited_handles == (1, 4)
    parent.send_request(request)
    assert supervisor.receive_request() == request

    ready = SupervisorBootstrapReady(
        nonce=request.nonce,
        supervisor_pid=4321,
        execution_id=uuid.uuid4().hex,
        endpoint_id=uuid.uuid4().hex,
        capability=b"c" * 32,
    )
    supervisor.send_ready(ready)
    assert parent.receive_ready(expected_nonce=request.nonce) == ready


def test_bootstrap_channel_enforces_one_shot_directional_use_and_close():
    api = FakePipeApi()
    parent, supervisor = WindowsSupervisorBootstrapChannel.create_pair(api=api)
    request = make_request()

    parent.send_request(request)
    with pytest.raises(SupervisorBootstrapTransportError, match="only once"):
        parent.send_request(request)
    with pytest.raises(SupervisorBootstrapTransportError, match="Only the parent"):
        supervisor.send_request(request)
    parent.close()
    parent.close()
    with pytest.raises(SupervisorBootstrapTransportError, match="closed"):
        parent.send_request(request)
    assert sorted(api.closed) == [2, 3]


def test_ready_channel_rejects_wrong_nonce_without_accepting_response():
    api = FakePipeApi()
    parent, supervisor = WindowsSupervisorBootstrapChannel.create_pair(api=api)
    request = make_request()
    ready = SupervisorBootstrapReady(
        nonce=str(uuid.uuid4()),
        supervisor_pid=4321,
        execution_id=uuid.uuid4().hex,
        endpoint_id=uuid.uuid4().hex,
        capability=b"c" * 32,
    )
    supervisor.send_ready(ready)
    with pytest.raises(SupervisorBootstrapError, match="nonce"):
        parent.receive_ready(expected_nonce=request.nonce)


def test_bootstrap_pipe_never_retries_after_partial_write_or_read_failure():
    class PartialWriteApi(FakePipeApi):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def write(self, handle, payload):
            self.calls += 1
            if self.calls == 1:
                return super().write(handle, payload[:2])
            raise OSError("simulated pipe write failure")

    write_api = PartialWriteApi()
    parent, _supervisor = WindowsSupervisorBootstrapChannel.create_pair(api=write_api)
    with pytest.raises(OSError, match="write failure"):
        parent.send_request(make_request())
    with pytest.raises(SupervisorBootstrapTransportError, match="only once"):
        parent.send_request(make_request())

    class PartialReadApi(FakePipeApi):
        def __init__(self):
            super().__init__()
            self.calls = 0

        def read(self, handle, size):
            self.calls += 1
            if self.calls == 1:
                return b"\x00"
            return b""

    read_api = PartialReadApi()
    _parent, supervisor = WindowsSupervisorBootstrapChannel.create_pair(api=read_api)
    with pytest.raises(SupervisorBootstrapTransportError, match="closed before"):
        supervisor.receive_request()
    with pytest.raises(SupervisorBootstrapTransportError, match="only once"):
        supervisor.receive_request()



def test_ready_channel_surfaces_bounded_startup_diagnostic():
    api = FakePipeApi()
    parent, supervisor = WindowsSupervisorBootstrapChannel.create_pair(api=api)
    supervisor.send_startup_error("RuntimeError", "trusted root reopen failed")
    with pytest.raises(
        SupervisorBootstrapTransportError,
        match="Supervisor startup failed: RuntimeError: trusted root reopen failed",
    ):
        parent.receive_ready(expected_nonce=make_request().nonce)
