from __future__ import annotations

import os
import uuid

import pytest

from integrations.windows_supervisor_bootstrap import SupervisorBootstrapRequest
from integrations.windows_supervisor_bootstrap_transport import WindowsSupervisorBootstrapChannel
from integrations.windows_supervisor_entrypoint import (
    WindowsSupervisorEntrypointError,
    run_supervisor_bootstrap,
)


class FakePipeApi:
    def __init__(self):
        self.queues = {10: bytearray(), 11: bytearray()}
        self.closed = []

    def create_pair(self):
        return 1, 2, 3, 4

    def write(self, handle, payload):
        queue = self.queues[10 if handle == 2 else 11]
        count = min(7, len(payload))
        queue.extend(payload[:count])
        return count

    def read(self, handle, size):
        queue = self.queues[10 if handle == 1 else 11]
        count = min(size, 5, len(queue))
        result = bytes(queue[:count])
        del queue[:count]
        return result

    def close(self, handle):
        self.closed.append(handle)


class FakeProcessApi:
    def __init__(self, parent_pid):
        self.parent = parent_pid
        self.cleared = []

    def clear_inherit(self, handle):
        self.cleared.append(handle)

    def parent_pid(self):
        return self.parent


class FakeLifecycle:
    def __init__(self, request):
        self.execution_id = str(uuid.uuid4())
        self.manifest = type("Manifest", (), {"endpoint_id": str(uuid.uuid4())})()
        self.request = request
        self.ready_published = False

    def run(self, *, on_ready):
        assert self.request.parent_pid == os.getpid()
        on_ready()
        self.ready_published = True
        return "finished"


def make_request():
    return SupervisorBootstrapRequest(
        nonce=str(uuid.uuid4()),
        parent_pid=os.getpid(),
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


def test_entrypoint_authenticates_parent_and_publishes_ready_from_lifecycle_barrier():
    pipes = FakePipeApi()
    parent, _unused = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    request = make_request()
    parent.send_request(request)
    env = {
        "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "1",
        "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE": "4",
        "PATH": r"C:\Windows",
    }
    process_api = FakeProcessApi(os.getpid())
    created = []

    def factory(received):
        assert received == request
        lifecycle = FakeLifecycle(received)
        created.append(lifecycle)
        return lifecycle

    result = run_supervisor_bootstrap(
        lifecycle_factory=factory,
        environ=env,
        process_api=process_api,
        pipe_api=pipes,
    )

    assert result == "finished"
    assert created[0].ready_published
    assert process_api.cleared == [1, 4]
    assert "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE" not in env
    assert "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE" not in env
    assert sorted(pipes.closed) == [1, 4]
    # Parent can authenticate the nonce-bound acknowledgement from its side.
    ready = parent.receive_ready(expected_nonce=request.nonce)
    assert ready.supervisor_pid == os.getpid()
    assert ready.execution_id == created[0].execution_id
    assert ready.endpoint_id == created[0].manifest.endpoint_id


def test_entrypoint_rejects_os_parent_mismatch_before_lifecycle_factory():
    pipes = FakePipeApi()
    parent, _unused = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    request = make_request()
    parent.send_request(request)
    process_api = FakeProcessApi(os.getpid() + 1)
    calls = []

    with pytest.raises(WindowsSupervisorEntrypointError, match="does not match"):
        run_supervisor_bootstrap(
            lifecycle_factory=lambda value: calls.append(value),
            environ={
                "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "1",
                "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE": "4",
            },
            process_api=process_api,
            pipe_api=pipes,
        )

    assert calls == []
    assert process_api.cleared == [1, 4]
    assert sorted(pipes.closed) == [1, 4]


def test_entrypoint_rejects_missing_handle_and_removes_bootstrap_environment():
    env = {"FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "01"}
    with pytest.raises(WindowsSupervisorEntrypointError, match="invalid"):
        run_supervisor_bootstrap(
            lifecycle_factory=lambda _request: None,
            environ=env,
            process_api=FakeProcessApi(os.getpid()),
            pipe_api=FakePipeApi(),
        )
    assert env == {}


def test_entrypoint_requires_lifecycle_to_publish_readiness():
    pipes = FakePipeApi()
    parent, _unused = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    request = make_request()
    parent.send_request(request)

    class NoReadyLifecycle(FakeLifecycle):
        def run(self, *, on_ready):
            return "not-ready"

    with pytest.raises(WindowsSupervisorEntrypointError, match="without publishing"):
        run_supervisor_bootstrap(
            lifecycle_factory=lambda value: NoReadyLifecycle(value),
            environ={
                "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "1",
                "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE": "4",
            },
            process_api=FakeProcessApi(os.getpid()),
            pipe_api=pipes,
        )
    assert sorted(pipes.closed) == [1, 4]


def test_entrypoint_closes_a_valid_handle_when_the_other_environment_value_is_missing():
    pipes = FakePipeApi()
    env = {"FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "7"}
    with pytest.raises(WindowsSupervisorEntrypointError, match="WRITE_HANDLE"):
        run_supervisor_bootstrap(
            lifecycle_factory=lambda _request: None,
            environ=env,
            process_api=FakeProcessApi(os.getpid()),
            pipe_api=pipes,
        )
    assert pipes.closed == [7]
    assert env == {}
