from __future__ import annotations

import subprocess
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from integrations.contracts import HarnessExecutionError, HarnessExecutionRequest
from integrations.hermes import HermesAdapter
from integrations.omp import OmpAdapter


def request(tmp_path: Path, **metadata: str) -> HarnessExecutionRequest:
    return HarnessExecutionRequest(
        task_id="task-1",
        attempt_id="attempt-1",
        role_id="implementer",
        prompt="Do the task",
        model_id="test-model",
        metadata={"cwd": str(tmp_path), **metadata},
    )


def test_hermes_command_uses_safe_one_shot_without_approval_bypass(tmp_path):
    adapter = HermesAdapter(executable="hermes-test", data_dir=tmp_path / "runs")
    command = adapter._build_command(request(tmp_path))
    assert command == [
        "hermes-test", "-z", "Do the task",
        "-m", "test-model",
    ]
    assert "--yolo" not in command
    assert "--accept-hooks" not in command


def test_omp_command_uses_text_print_without_auto_approval(tmp_path):
    adapter = OmpAdapter(executable="omp-test", data_dir=tmp_path / "runs")
    command = adapter._build_command(request(tmp_path))
    assert command == [
        "omp-test", "--mode=text", "--print",
        "--model=test-model", "Do the task",
    ]
    assert "--auto-approve" not in command
    assert "--approval-mode=yolo" not in command


def test_metadata_model_overrides_request_model(tmp_path):
    req = request(tmp_path, model="provider/model-x")
    hermes = HermesAdapter(executable="hermes-test", data_dir=tmp_path / "runs")
    omp = OmpAdapter(executable="omp-test", data_dir=tmp_path / "runs")
    assert hermes._build_command(req)[-1] == "provider/model-x"
    assert omp._build_command(req)[-2] == "--model=provider/model-x"


@pytest.mark.parametrize("adapter_type", [HermesAdapter, OmpAdapter])
def test_start_and_poll_running_process(adapter_type, tmp_path, monkeypatch):
    output = b"partial output"
    class FakeProcess:
        pid = 12345
        returncode = None
        def __init__(self):
            self.stdout = io.BytesIO(output)
        def poll(self):
            return self.returncode
        def wait(self, timeout=None):
            return self.returncode
        def kill(self):
            self.returncode = -9

    def fake_popen(command, **kwargs):
        assert kwargs["stdout"] == subprocess.PIPE
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    adapter = adapter_type(
        executable="fake-harness",
        data_dir=tmp_path / "runs",
    )
    execution = adapter.start(request(tmp_path))
    adapter._executions[execution.execution_id].reader.join(timeout=1)
    result = adapter.get_result(execution.execution_id)
    assert execution.status == "running"
    assert result.status == "running"
    assert result.output == "partial output"


@pytest.mark.parametrize("adapter_type", [HermesAdapter, OmpAdapter])
@pytest.mark.parametrize(
    ("exit_code", "expected"),
    [(0, "succeeded"), (7, "failed")],
)
def test_terminal_process_result(adapter_type, exit_code, expected, tmp_path, monkeypatch):
    class FakeProcess:
        pid = 54321
        returncode = exit_code
        def __init__(self):
            self.stdout = io.BytesIO(b"finished")
        def poll(self):
            return self.returncode
        def wait(self, timeout=None):
            return self.returncode

    def fake_popen(command, **kwargs):
        assert kwargs["stdout"] == subprocess.PIPE
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    adapter = adapter_type(
        executable="fake-harness",
        data_dir=tmp_path / "runs",
    )
    execution = adapter.start(request(tmp_path))
    result = adapter.get_result(execution.execution_id)
    assert result.status == expected
    assert result.output == "finished"
    if expected == "failed":
        assert result.error_category == "process-exit"


def test_unknown_execution_does_not_claim_restart_recovery(tmp_path):
    adapter = HermesAdapter(executable="hermes-test", data_dir=tmp_path / "runs")
    with pytest.raises(HarnessExecutionError, match="does not support restart recovery"):
        adapter.get_result("unknown")


def test_missing_working_directory_is_rejected(tmp_path):
    adapter = OmpAdapter(executable="omp-test", data_dir=tmp_path / "runs")
    req = request(tmp_path, cwd=str(tmp_path / "missing"))
    with pytest.raises(HarnessExecutionError, match="working directory"):
        adapter.start(req)
