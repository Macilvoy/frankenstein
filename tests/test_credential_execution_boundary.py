import io
import json

import pytest

from core.credentials.delivery import HarnessCredentialCapabilities
from core.credentials.leases import CredentialLease
from core.credentials.preparation import prepare_credential_delivery
from core.credentials.providers import CredentialValue
from integrations.codex import CodexAdapter
from integrations.contracts import HarnessExecutionRequest


def test_codex_persists_only_redacted_managed_credential_events(
    tmp_path, monkeypatch
):
    secret = "codex-managed-secret-value"
    lease = CredentialLease(
        execution_id="codex-credential-execution",
        harness_id="codex",
        credentials={"token": CredentialValue(secret)},
        allowed_credential_ids=frozenset({"token"}),
    )
    capabilities = HarnessCredentialCapabilities(
        harness_id="codex",
        supported_methods=frozenset({"environment"}),
        environment_allowlist=frozenset({"CODEX_TEST_TOKEN"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    delivery = prepare_credential_delivery(
        lease=lease,
        capabilities=capabilities,
        method="environment",
        credential_ids=("token",),
        environment_bindings={"token": "CODEX_TEST_TOKEN"},
    )
    session_id = "codex-session-test"
    events = [
        {"type": "thread.started", "thread_id": session_id},
        {
            "type": "item.completed",
            "item": {
                "type": "agent_message",
                "text": f"safe response {secret}",
            },
        },
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}},
    ]
    captured = {}

    class FakeProcess:
        pid = 45678
        returncode = None
        def __init__(self):
            self.stdin = io.BytesIO()
            self.stdout = FakeStream(self)
        def poll(self):
            return self.returncode

    class FakeStream:
        def __init__(self, process):
            self.process = process
            self.stream = io.BytesIO(
                ("\n".join(json.dumps(event) for event in events) + "\n").encode()
            )
        def read1(self, size):
            chunk = self.stream.read1(size)
            if not chunk:
                self.process.returncode = 0
            return chunk
        def close(self):
            self.stream.close()

    def fake_popen(command, **kwargs):
        captured.update(kwargs["env"])
        assert kwargs["stdout"] == __import__("subprocess").PIPE
        assert "--output-last-message" not in command
        return FakeProcess()

    monkeypatch.setattr("integrations.codex._execution_data_root", lambda: tmp_path)
    monkeypatch.setattr("integrations.codex._windows_process_identity", lambda _pid: "123")
    monkeypatch.setattr("integrations.codex.subprocess.Popen", fake_popen)

    adapter = CodexAdapter(
        executable="codex-test",
        start_timeout_seconds=2,
    )
    request = HarnessExecutionRequest(
        task_id="task-codex-secret",
        attempt_id="attempt-codex-secret",
        role_id="implementer",
        prompt="Run the task",
        execution_id="codex-credential-execution",
        prepared_credentials=delivery,
    )

    execution = adapter.start(request)
    record = adapter._executions[execution.execution_id]
    assert record.reader is not None
    record.reader.join(timeout=1)
    result = adapter.get_result(execution.execution_id)

    persisted_events = record.event_log_path.read_text(encoding="utf-8")
    assert captured["CODEX_TEST_TOKEN"] == secret
    assert secret not in persisted_events
    assert "[REDACTED]" in persisted_events
    assert secret not in record.output
    assert record.output == "safe response [REDACTED]"
    assert lease.closed
    assert result.status == "succeeded"



@pytest.mark.parametrize(
    "execution_id",
    ["../outside", "..\\outside", "/absolute", "two/parts", "contains space", ""],
)
def test_execution_request_rejects_unsafe_storage_identifiers(execution_id):
    with pytest.raises(ValueError, match="execution_id"):
        HarnessExecutionRequest(
            task_id="task",
            attempt_id="attempt",
            role_id="implementer",
            prompt="test",
            execution_id=execution_id,
        )
