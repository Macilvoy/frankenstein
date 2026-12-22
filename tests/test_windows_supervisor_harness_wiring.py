from uuid import uuid4

import pytest

from integrations.contracts import HarnessExecutionRequest, HarnessExecutionResult
from integrations.hermes import HermesAdapter
from integrations.omp import OmpAdapter
from integrations.windows_supervisor_adapter import DetachedSupervisorLaunch
from integrations.windows_supervisor_client import WindowsSupervisorExecutionClient


def _request(tmp_path, *, metadata=None):
    return HarnessExecutionRequest(
        task_id=str(uuid4()),
        attempt_id=str(uuid4()),
        role_id="implementer",
        prompt="continue the task",
        model_id="local/qwen",
        metadata={"cwd": str(tmp_path), **(metadata or {})},
    )


def _launch():
    client = WindowsSupervisorExecutionClient(
        endpoint_id=uuid4().hex,
        execution_id=uuid4().hex,
        capability=b"x" * 32,
        api_factory=lambda: object(),
    )
    return DetachedSupervisorLaunch(
        client=client,
        endpoint_id=client.endpoint_id,
        execution_id=client.execution_id,
        supervisor_pid=4321,
    )


@pytest.mark.parametrize(
    ("adapter_type", "executable", "metadata", "expected"),
    [
        (
            HermesAdapter,
            r"C:\Tools\hermes.exe",
            {"native_session_id": "hermes-session-7"},
            [
                r"C:\Tools\hermes.exe", "chat", "-q", "continue the task",
                "--format", "stream-json", "--resume", "hermes-session-7",
                "-m", "local/qwen",
            ],
        ),
        (
            OmpAdapter,
            r"C:\Tools\omp.exe",
            {"native_session_id": "7c7e6f6c-7d10-4a8b-9e42-01a9a0e9d2a1"},
            [
                r"C:\Tools\omp.exe", "--mode=text", "--print",
                "--session-id=7c7e6f6c-7d10-4a8b-9e42-01a9a0e9d2a1",
                "--model=local/qwen", "continue the task",
            ],
        ),
    ],
)
def test_native_harness_adapter_can_opt_into_detached_supervisor(
    tmp_path, adapter_type, executable, metadata, expected
):
    launches = []
    adapter = adapter_type(
        executable,
        detached_launch=lambda request, command, cwd: (
            launches.append((request, command, cwd)) or _launch()
        ),
        detached_persistence_factory=lambda _execution_id: lambda _payload, _sequence: True,
        detached_terminal_commit=lambda *_args: True,
    )

    execution = adapter.start(_request(tmp_path, metadata=metadata))

    assert execution.status == "running"
    assert execution.metadata["dispatch_mode"] == "detached_windows_supervisor"
    assert execution.native_session_id == metadata.get("native_session_id")
    request, command, cwd = launches[0]
    assert list(command) == expected
    assert cwd == str(tmp_path.resolve())
    assert request.metadata["cwd"] == cwd


def test_omp_detached_path_generates_and_preserves_native_session_id(tmp_path):
    launches = []
    adapter = OmpAdapter(
        r"C:\Tools\omp.exe",
        detached_launch=lambda request, command, cwd: (
            launches.append((request, command, cwd)) or _launch()
        ),
        detached_persistence_factory=lambda _execution_id: lambda _payload, _sequence: True,
        detached_terminal_commit=lambda *_args: True,
    )

    adapter.start(_request(tmp_path))

    request, command, _cwd = launches[0]
    session_id = request.metadata["native_session_id"]
    assert len(session_id) == 36
    assert f"--session-id={session_id}" in command


def test_detached_configuration_requires_both_launch_and_persistence_providers():
    with pytest.raises(ValueError, match="configured together"):
        HermesAdapter(r"C:\Tools\hermes.exe", detached_launch=lambda *_: _launch())


def test_default_harness_adapters_remain_process_local_when_not_configured():
    assert HermesAdapter(r"C:\Tools\hermes.exe")._detached_bridge is None
    assert OmpAdapter(r"C:\Tools\omp.exe")._detached_bridge is None


def test_harness_adapter_delegates_poll_and_cancel_to_detached_bridge(tmp_path, monkeypatch):
    launch = _launch()
    adapter = HermesAdapter(
        r"C:\Tools\hermes.exe",
        detached_launch=lambda *_args: launch,
        detached_persistence_factory=lambda _execution_id: lambda _payload, _sequence: True,
        detached_terminal_commit=lambda *_args: True,
    )
    execution = adapter.start(_request(tmp_path))
    expected_result = HarnessExecutionResult(execution_id=execution.execution_id, status="running")
    calls = []
    monkeypatch.setattr(
        adapter._detached_bridge, "get_result",
        lambda execution_id: calls.append(("poll", execution_id)) or expected_result,
    )
    monkeypatch.setattr(
        adapter._detached_bridge, "cancel",
        lambda execution_id: calls.append(("cancel", execution_id)),
    )

    assert adapter.get_result(execution.execution_id) is expected_result
    adapter.cancel(execution.execution_id)
    assert calls == [
        ("poll", execution.execution_id),
        ("cancel", execution.execution_id),
    ]


def test_hermes_detached_terminal_result_recovers_native_session_id(tmp_path, monkeypatch):
    adapter = HermesAdapter(
        r"C:\Tools\hermes.exe",
        detached_launch=lambda *_args: _launch(),
        detached_persistence_factory=lambda _execution_id: lambda _payload, _sequence: True,
        detached_terminal_commit=lambda *_args: True,
    )
    execution = adapter.start(_request(tmp_path))
    raw_output = (
        '{"type":"system","session_id":"hermes-native-session"}\n'
        '{"type":"result","session_id":"hermes-native-session"}'
    )
    terminal = HarnessExecutionResult(
        execution_id=execution.execution_id,
        status="succeeded",
        output=raw_output,
    )
    monkeypatch.setattr(adapter._detached_bridge, "get_result", lambda _id: terminal)

    result = adapter.get_result(execution.execution_id)

    assert result.metadata["native_session_id"] == "hermes-native-session"
