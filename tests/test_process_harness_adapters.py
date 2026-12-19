from __future__ import annotations

import subprocess
import io
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from integrations.contracts import HarnessExecutionError, HarnessExecutionRequest
from integrations.hermes import HermesAdapter
from integrations.omp import OmpAdapter
from core.credentials.delivery import HarnessCredentialCapabilities
from core.credentials.leases import CredentialLease
from core.credentials.preparation import prepare_credential_delivery
from core.credentials.providers import CredentialValue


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
    class FakeStream:
        def __init__(self):
            self.first = True
            self.waiting = threading.Event()
            self.finished = threading.Event()
        def read1(self, _size):
            if self.first:
                self.first = False
                return output
            self.waiting.set()
            self.finished.wait(timeout=2)
            return b""
        def close(self):
            self.finished.set()

    class FakeProcess:
        pid = 12345
        returncode = None
        def __init__(self):
            self.stdout = FakeStream()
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
    record = adapter._executions[execution.execution_id]
    assert record.process.stdout.waiting.wait(timeout=1)
    result = adapter.get_result(execution.execution_id)
    assert execution.status == "running"
    assert result.status == "running"
    assert result.output == "partial output"
    record.process.returncode = 0
    record.process.stdout.finished.set()
    record.reader.join(timeout=1)
    assert adapter.get_result(execution.execution_id).status == "succeeded"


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



def test_credential_environment_is_narrow_and_output_is_redacted(
    tmp_path, monkeypatch
):
    secret = "managed-test-secret-value"
    monkeypatch.setenv("UNRELATED_PARENT_SECRET", "must-not-be-inherited")
    lease = CredentialLease(
        execution_id="credential-execution-1",
        harness_id="hermes",
        credentials={"token": CredentialValue(secret)},
        allowed_credential_ids=frozenset({"token"}),
    )
    capabilities = HarnessCredentialCapabilities(
        harness_id="hermes",
        supported_methods=frozenset({"environment"}),
        environment_allowlist=frozenset({"HERMES_TEST_TOKEN"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    delivery = prepare_credential_delivery(
        lease=lease,
        capabilities=capabilities,
        method="environment",
        credential_ids=("token",),
        environment_bindings={"token": "HERMES_TEST_TOKEN"},
    )

    class FakeStream:
        def __init__(self):
            payload = f"before {secret} after".encode("utf-8")
            split = payload.index(secret.encode("utf-8")) + 9
            self.chunks = [payload[:split], payload[split:]]
        def read1(self, _size):
            return self.chunks.pop(0) if self.chunks else b""
        def close(self):
            self.chunks.clear()

    class FakeProcess:
        pid = 67890
        returncode = 0
        def __init__(self):
            self.stdout = FakeStream()
        def poll(self):
            return self.returncode
        def wait(self, timeout=None):
            return self.returncode
        def kill(self):
            self.returncode = -9

    captured = {}
    def fake_popen(command, **kwargs):
        captured.update(kwargs["env"])
        assert kwargs["stdout"] == subprocess.PIPE
        return FakeProcess()

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    adapter = HermesAdapter(
        executable="fake-hermes",
        data_dir=tmp_path / "runs",
    )
    req = HarnessExecutionRequest(
        task_id="task-credential",
        attempt_id="attempt-credential",
        role_id="implementer",
        prompt="Run with a managed credential",
        metadata={"cwd": str(tmp_path)},
        execution_id="credential-execution-1",
        prepared_credentials=delivery,
    )

    execution = adapter.start(req)
    record = adapter._executions[execution.execution_id]
    record.reader.join(timeout=1)

    assert captured["HERMES_TEST_TOKEN"] == secret
    assert "UNRELATED_PARENT_SECRET" not in captured
    persisted = record.output_path.read_text(encoding="utf-8")
    assert secret not in persisted
    assert "[REDACTED]" in persisted
    result = adapter.get_result(execution.execution_id)
    assert lease.closed
    assert result.output == "before [REDACTED] after"


def test_prepared_credentials_require_matching_execution_identity(tmp_path):
    lease = CredentialLease(
        execution_id="lease-execution",
        harness_id="hermes",
        credentials={"token": CredentialValue("secret-value")},
        allowed_credential_ids=frozenset({"token"}),
    )
    capabilities = HarnessCredentialCapabilities(
        harness_id="hermes",
        supported_methods=frozenset({"environment"}),
        environment_allowlist=frozenset({"HERMES_TEST_TOKEN"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    delivery = prepare_credential_delivery(
        lease=lease,
        capabilities=capabilities,
        method="environment",
        credential_ids=("token",),
        environment_bindings={"token": "HERMES_TEST_TOKEN"},
    )
    with pytest.raises(ValueError, match="execution_id"):
        HarnessExecutionRequest(
            task_id="task",
            attempt_id="attempt",
            role_id="implementer",
            prompt="test",
            execution_id="different-execution",
            prepared_credentials=delivery,
        )
