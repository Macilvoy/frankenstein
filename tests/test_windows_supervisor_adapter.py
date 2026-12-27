from uuid import uuid4
from types import SimpleNamespace

import pytest

from integrations.contracts import HarnessExecutionRequest
from integrations import windows_supervisor_adapter as supervisor_adapter_module
from integrations.windows_supervisor_adapter import (
    DetachedSupervisorAdapterBridge,
    DetachedSupervisorAdapterError,
    DetachedSupervisorLaunch,
    complete_detached_supervisor_launch,
)
from integrations.windows_supervisor_bootstrap import SupervisorBootstrapReady
from integrations.windows_supervisor_client import (
    SupervisorOutputBatch,
    SupervisorRemoteStatus,
    WindowsSupervisorExecutionClient,
)


def make_request(tmp_path):
    return HarnessExecutionRequest(
        task_id=str(uuid4()), attempt_id=str(uuid4()), role_id="implementer",
        prompt="run task", metadata={"cwd": str(tmp_path)},
    )


def make_launch(monkeypatch, *, state="running", exit_code=None, terminal=False):
    client = WindowsSupervisorExecutionClient(
        endpoint_id=uuid4().hex, execution_id=uuid4().hex, capability=b"x" * 32,
        api_factory=lambda: object(),
    )
    monkeypatch.setattr(client, "status", lambda: SupervisorRemoteStatus(
        state, exit_code, 1, False,
    ))
    monkeypatch.setattr(client, "read_output", lambda after, **kwargs: SupervisorOutputBatch(
        after, 1, b"redacted output", terminal,
    ))
    monkeypatch.setattr(client, "acknowledge_terminal", lambda: None)
    monkeypatch.setattr(client, "cancel", lambda: {"cancel_requested": True, "state": "cancelling"})
    launch = DetachedSupervisorLaunch(client, client.endpoint_id, client.execution_id, 1234)
    return launch


def test_bridge_starts_with_trusted_launch_and_returns_supervisor_metadata(tmp_path, monkeypatch):
    launch = make_launch(monkeypatch)
    committed = []
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes",
        launch=lambda request, command, cwd: launch,
        command_builder=lambda request: ("hermes", "chat", "-q", request.prompt),
        persistence_factory=lambda execution_id: lambda payload, seq: committed.append(
            (execution_id, payload, seq)
        ) or True,
    )

    execution = bridge.start(make_request(tmp_path))

    assert execution.execution_id == launch.execution_id
    assert execution.status == "running"
    assert execution.metadata["dispatch_mode"] == "detached_windows_supervisor"
    assert execution.metadata["supervisor_pid"] == "1234"
    assert bridge.recovery_capabilities == frozenset()


def test_bridge_rejects_oversized_windows_argv_prompt_before_launch(tmp_path, monkeypatch):
    request = make_request(tmp_path)
    request = HarnessExecutionRequest(
        task_id=request.task_id,
        attempt_id=request.attempt_id,
        role_id=request.role_id,
        prompt="x" * 30001,
        metadata=request.metadata,
    )
    launched = []
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="omp",
        launch=lambda *args: launched.append(args),
        command_builder=lambda current: ("omp", "--print", current.prompt),
        persistence_factory=lambda _execution_id: lambda _payload, _sequence: True,
    )
    monkeypatch.setattr(supervisor_adapter_module.os, "name", "nt")

    with pytest.raises(DetachedSupervisorAdapterError, match="command-line budget"):
        bridge.start(request)

    assert launched == []


def test_bridge_rejects_invalid_command_and_missing_cwd(tmp_path, monkeypatch):
    launch = make_launch(monkeypatch)
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="omp", launch=lambda *_: launch,
        command_builder=lambda _request: [],
        persistence_factory=lambda _execution_id: lambda _payload, _seq: True,
    )
    with pytest.raises(DetachedSupervisorAdapterError, match="command"):
        bridge.start(make_request(tmp_path))

    request = make_request(tmp_path)
    request = HarnessExecutionRequest(
        task_id=request.task_id, attempt_id=request.attempt_id, role_id=request.role_id,
        prompt=request.prompt,
    )
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="omp", launch=lambda *_: launch,
        command_builder=lambda _request: ("omp", "--print"),
        persistence_factory=lambda _execution_id: lambda _payload, _seq: True,
    )
    with pytest.raises(DetachedSupervisorAdapterError, match="working directory"):
        bridge.start(request)


def test_bridge_persists_output_before_reporting_running(tmp_path, monkeypatch):
    launch = make_launch(monkeypatch)
    committed = []
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes", launch=lambda *_: launch,
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: lambda payload, seq: committed.append(
            (payload, seq)
        ) or True,
    )
    execution = bridge.start(make_request(tmp_path))

    result = bridge.get_result(execution.execution_id)

    assert result.status == "running"
    assert result.output == "redacted output"
    assert committed == [(b"redacted output", 1)]


def test_bridge_cancel_uses_supervisor_control_not_local_process(tmp_path, monkeypatch):
    launch = make_launch(monkeypatch)
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="omp", launch=lambda *_: launch,
        command_builder=lambda _request: ("omp", "--print"),
        persistence_factory=lambda _execution_id: lambda _payload, _seq: True,
    )
    execution = bridge.start(make_request(tmp_path))

    bridge.cancel(execution.execution_id)

    assert bridge._records[execution.execution_id].cancelled is True


def test_bridge_does_not_accept_task_metadata_as_capability(tmp_path, monkeypatch):
    launch = make_launch(monkeypatch)
    request = make_request(tmp_path)
    request = HarnessExecutionRequest(
        task_id=request.task_id, attempt_id=request.attempt_id, role_id=request.role_id,
        prompt=request.prompt, metadata={**request.metadata, "supervisor_capability": "x" * 32},
    )
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes", launch=lambda *_: launch,
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: lambda _payload, _seq: True,
    )

    execution = bridge.start(request)
    assert execution.execution_id == launch.execution_id


def test_launch_result_factory_consumes_nonce_verified_ready_and_retains_native_handle(monkeypatch):
    client = WindowsSupervisorExecutionClient(
        endpoint_id=uuid4().hex, execution_id=uuid4().hex, capability=b"x" * 32,
        api_factory=lambda: object(),
    )
    closed = []

    class NativeLaunch:
        pid = 4321

        def create_client(self, *, api_factory=None):
            assert api_factory is None
            return client

        def close(self):
            closed.append(True)

    ready = SupervisorBootstrapReady(
        nonce=str(uuid4()), supervisor_pid=4321,
        execution_id=client.execution_id, endpoint_id=client.endpoint_id,
        capability=b"y" * 32,
    )
    result = DetachedSupervisorLaunch.from_verified_ready(NativeLaunch(), ready)

    assert result.client is client
    assert result.execution_id == ready.execution_id
    result.close()
    assert closed == [True]


def test_launch_result_factory_rejects_mismatched_native_process_identity():
    client = WindowsSupervisorExecutionClient(
        endpoint_id=uuid4().hex, execution_id=uuid4().hex, capability=b"x" * 32,
        api_factory=lambda: object(),
    )
    class NativeLaunch:
        pid = 4322

        def create_client(self, *, api_factory=None):
            raise AssertionError("must reject PID mismatch before creating client")

    ready = SupervisorBootstrapReady(
        nonce=str(uuid4()), supervisor_pid=4321,
        execution_id=client.execution_id, endpoint_id=client.endpoint_id,
        capability=b"y" * 32,
    )
    with pytest.raises(DetachedSupervisorAdapterError, match="PID"):
        DetachedSupervisorLaunch.from_verified_ready(NativeLaunch(), ready)


def test_complete_launch_handshake_sends_request_waits_ready_and_returns_client():
    client = WindowsSupervisorExecutionClient(
        endpoint_id=uuid4().hex, execution_id=uuid4().hex, capability=b"x" * 32,
        api_factory=lambda: object(),
    )
    ready = SupervisorBootstrapReady(
        nonce=str(uuid4()), supervisor_pid=4321,
        execution_id=client.execution_id, endpoint_id=client.endpoint_id,
        capability=b"y" * 32,
    )

    class NativeLaunch:
        pid = 4321

        def __init__(self):
            self.sent = False
            self.closed = False

        def send_request(self):
            self.sent = True

        def receive_ready(self, *, timeout_seconds):
            assert self.sent
            assert timeout_seconds == 12
            return ready

        def create_client(self, *, api_factory=None):
            return client

        def terminate(self):
            raise AssertionError("successful handshake must not terminate")

        def close(self):
            self.closed = True

    native = NativeLaunch()
    result = complete_detached_supervisor_launch(native, timeout_seconds=12)

    assert result.client is client
    assert result.native_launch is native
    assert native.sent is True
    assert native.closed is False


def test_bridge_terminates_and_closes_launch_when_startup_setup_fails(tmp_path, monkeypatch):
    client_launch = make_launch(monkeypatch)
    actions = []

    class NativeLaunch:
        def terminate(self):
            actions.append("terminate")

        def close(self):
            actions.append("close")

    launch = DetachedSupervisorLaunch(
        client=client_launch.client, endpoint_id=client_launch.endpoint_id,
        execution_id=client_launch.execution_id, supervisor_pid=client_launch.supervisor_pid,
        native_launch=NativeLaunch(),
    )
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes", launch=lambda *_: launch,
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: (_ for _ in ()).throw(RuntimeError("store unavailable")),
    )

    with pytest.raises(DetachedSupervisorAdapterError, match="launch failed"):
        bridge.start(make_request(tmp_path))

    assert actions == ["terminate", "close"]


def test_terminal_acknowledgement_waits_for_worker_owned_task_finalization(tmp_path, monkeypatch):
    launch = make_launch(monkeypatch, state="terminal", exit_code=0, terminal=True)
    events = []
    launch.client.acknowledge_terminal = lambda: events.append("supervisor-ack")
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes",
        launch=lambda *_args: launch,
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: lambda payload, seq: (
            events.append(("output-persist", payload, seq)) or True
        ),
    )
    closed = []

    class NativeLaunch:
        def close(self):
            closed.append(True)

    launch = DetachedSupervisorLaunch(
        client=launch.client, endpoint_id=launch.endpoint_id,
        execution_id=launch.execution_id, supervisor_pid=launch.supervisor_pid,
        native_launch=NativeLaunch(),
    )
    bridge._launch = lambda *_args: launch
    execution = bridge.start(make_request(tmp_path))

    result = bridge.get_result(execution.execution_id)

    assert result.status == "succeeded"
    assert events == [("output-persist", b"redacted output", 1)]
    assert bridge._records[execution.execution_id].terminal_result is result
    assert closed == []

    bridge.acknowledge_terminal(execution.execution_id)

    assert events[-1] == "supervisor-ack"
    assert closed == [True]


def test_terminal_ack_preserves_authenticated_stage_and_error_code(tmp_path, monkeypatch):
    launch = make_launch(monkeypatch, state="terminal", exit_code=0, terminal=True)

    def reject_ack():
        from integrations.windows_supervisor_client import WindowsSupervisorClientError
        raise WindowsSupervisorClientError(
            "Supervisor rejected terminal ACK at persist_terminal_ack "
            "(SupervisorReconciliationError/capture_not_finalized)."
        )

    launch.client.acknowledge_terminal = reject_ack
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes",
        launch=lambda *_args: launch,
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: lambda _payload, _seq: True,
    )
    execution = bridge.start(make_request(tmp_path))
    result = bridge.get_result(execution.execution_id)
    assert result.status == "succeeded"

    with pytest.raises(
        DetachedSupervisorAdapterError,
        match="persist_terminal_ack.*capture_not_finalized",
    ):
        bridge.acknowledge_terminal(execution.execution_id)


def test_bridge_restores_live_execution_from_durable_output_cursor(tmp_path, monkeypatch):
    request = make_request(tmp_path)
    client = WindowsSupervisorExecutionClient(
        endpoint_id=uuid4().hex, execution_id=uuid4().hex, capability=b"x" * 32,
        api_factory=lambda: object(),
    )
    monkeypatch.setattr(client, "status", lambda: SupervisorRemoteStatus(
        "running", None, 8, False,
    ))
    monkeypatch.setattr(client, "read_output", lambda after, **kwargs: SupervisorOutputBatch(
        after, 8, b"new output", False,
    ))
    stored = [(3, b"old output"), (6, b"middle output")]

    class DurablePersistence:
        def __call__(self, payload, sequence):
            stored.append((sequence, payload))
            return True

        @property
        def next_sequence(self):
            return stored[-1][0]

        def output_bytes(self):
            return b"".join(payload for _sequence, payload in stored)

    persistence = DurablePersistence()
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes",
        launch=lambda *_args: (_ for _ in ()).throw(AssertionError("restore must not launch")),
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: persistence,
    )
    identity = SimpleNamespace(
        task_id=request.task_id,
        attempt_id=request.attempt_id,
        harness_id="hermes",
        endpoint_id=client.endpoint_id,
        execution_id=client.execution_id,
        supervisor_pid=1234,
        root_id="trusted-root",
    )
    reconnected = SimpleNamespace(identity=identity, client=client)

    execution = bridge.restore(request, reconnected)
    result = bridge.get_result(execution.execution_id)

    assert execution.metadata["capture_sequence"] == "6"
    assert result.output == "old outputmiddle outputnew output"
    assert persistence.next_sequence == 8


def test_bridge_restore_existing_uses_authenticated_provider_without_launch(tmp_path, monkeypatch):
    request = make_request(tmp_path)
    launch = make_launch(monkeypatch)
    identity = SimpleNamespace(
        task_id=request.task_id, attempt_id=request.attempt_id,
        harness_id="hermes", endpoint_id=launch.endpoint_id,
        execution_id=launch.execution_id, supervisor_pid=launch.supervisor_pid,
        root_id="trusted-root",
    )
    reconnected = SimpleNamespace(identity=identity, client=launch.client)

    class ReconnectProvider:
        def __init__(self):
            self.calls = []

        def reconnect(self, *, task_id, attempt_id):
            self.calls.append((task_id, attempt_id))
            return reconnected

    provider = ReconnectProvider()
    class DurablePersistence:
        next_sequence = 0

        def __call__(self, _payload, _sequence):
            return True

        def output_bytes(self):
            return b""

    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes",
        launch=lambda *_: (_ for _ in ()).throw(AssertionError("restore must not launch")),
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: DurablePersistence(),
        reconnect_provider=provider,
    )

    execution = bridge.restore_existing(request)

    from integrations.contracts import ExecutionRecoveryCapability
    assert bridge.recovery_capabilities == frozenset({
        ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT,
        ExecutionRecoveryCapability.TERMINAL_STATE_RECONCILIATION,
    })
    assert provider.calls == [(request.task_id, request.attempt_id)]
    assert execution.execution_id == launch.execution_id


def test_bridge_refuses_live_restore_without_durable_cursor_reader(tmp_path, monkeypatch):
    request = make_request(tmp_path)
    launch = make_launch(monkeypatch)
    identity = SimpleNamespace(
        task_id=request.task_id, attempt_id=request.attempt_id,
        harness_id="hermes", endpoint_id=launch.endpoint_id,
        execution_id=launch.execution_id, supervisor_pid=launch.supervisor_pid,
        root_id="trusted-root",
    )
    reconnected = SimpleNamespace(identity=identity, client=launch.client)
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes", launch=lambda *_: launch,
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: lambda _payload, _sequence: True,
    )

    with pytest.raises(DetachedSupervisorAdapterError, match="durable output store"):
        bridge.restore(request, reconnected)


def test_restored_execution_cancellation_uses_existing_supervisor_and_finalizes_cancelled(
    tmp_path, monkeypatch,
):
    request = make_request(tmp_path)
    client = WindowsSupervisorExecutionClient(
        endpoint_id=uuid4().hex, execution_id=uuid4().hex,
        capability=b"x" * 32, api_factory=lambda: object(),
    )
    events = []
    monkeypatch.setattr(client, "status", lambda: SupervisorRemoteStatus(
        "terminal", 1, 1, True,
    ))
    monkeypatch.setattr(client, "read_output", lambda after, **kwargs: SupervisorOutputBatch(
        after, 1, b"cancelled tail", True,
    ))
    monkeypatch.setattr(client, "cancel", lambda: (
        events.append("remote-cancel") or {
            "cancel_requested": True, "state": "cancelling",
        }
    ))

    class DurablePersistence:
        next_sequence = 0

        def __call__(self, _payload, _sequence):
            return True

        def output_bytes(self):
            return b"output before worker restart"

    identity = SimpleNamespace(
        task_id=request.task_id,
        attempt_id=request.attempt_id,
        harness_id="hermes",
        endpoint_id=client.endpoint_id,
        execution_id=client.execution_id,
        supervisor_pid=4321,
        root_id="trusted-root",
    )
    reconnected = SimpleNamespace(identity=identity, client=client)
    bridge = DetachedSupervisorAdapterBridge(
        harness_id="hermes",
        launch=lambda *_args: (_ for _ in ()).throw(
            AssertionError("cancellation after restore must not launch")
        ),
        command_builder=lambda _request: ("hermes", "chat"),
        persistence_factory=lambda _execution_id: DurablePersistence(),
    )

    restored = bridge.restore(request, reconnected)
    bridge.cancel(restored.execution_id)
    result = bridge.get_result(restored.execution_id)

    assert events == ["remote-cancel"]
    assert result.status == "cancelled"
    assert result.output == "output before worker restartcancelled tail"

