import hashlib
import json
import uuid
from datetime import datetime, timezone

import pytest

import integrations.codex as codex_module
from integrations.codex import CodexAdapter
from integrations.contracts import (
    ExecutionRecoveryCapability,
    HarnessExecutionError,
    HarnessExecutionRequest,
)



def test_codex_declares_only_platform_verified_recovery_capabilities():
    capabilities = CodexAdapter().recovery_capabilities

    assert (
        ExecutionRecoveryCapability.TERMINAL_STATE_RECONCILIATION
        in capabilities
    )
    assert (
        ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT in capabilities
    ) is (codex_module.os.name == "nt")


def test_adapter_prompt_suffix_is_in_final_fingerprint():
    request = HarnessExecutionRequest(
        task_id="task-suffix",
        attempt_id="attempt-suffix",
        role_id="implementer",
        prompt="Run the task",
        context={"README.md": "Reference"},
    )
    base = request.prepare_native_delivery(transport="stdin")
    suffix = "\\n\\nCodex artifact destination instruction.\\n"
    delivered = base.append_native_prompt_suffix(
        suffix, suffix_id="codex_artifact_destination"
    )

    assert delivered.metadata["frank_request_delivery_base_sha256"] == hashlib.sha256(
        base.prompt.encode("utf-8")
    ).hexdigest()
    assert delivered.metadata["frank_request_delivery_sha256"] == hashlib.sha256(
        delivered.prompt.encode("utf-8")
    ).hexdigest()
    assert delivered.metadata["frank_request_delivery_adapter_suffix_id"] == (
        "codex_artifact_destination"
    )
    assert delivered.append_native_prompt_suffix(
        suffix, suffix_id="codex_artifact_destination"
    ) is delivered


def test_codex_command_translates_harness_qualified_model_id(tmp_path):
    adapter = CodexAdapter(executable="codex-test")
    request = HarnessExecutionRequest(
        task_id="task-model",
        attempt_id="attempt-model",
        role_id="implementer",
        prompt="Run the task",
        model_id="codex/gpt-6-luna",
        metadata={"cwd": str(tmp_path)},
    )

    command, cwd = adapter._command(request, tmp_path / "last-message.txt")

    assert command[command.index("--model") + 1] == "gpt-6-luna"
    assert cwd == tmp_path.resolve()


def _make_execution(tmp_path, monkeypatch, events, *, warning=False, partial=False):
    execution_id = str(uuid.uuid4())
    directory = tmp_path / execution_id
    directory.mkdir()

    session_id = "codex-session-recovery-test"
    manifest_path = directory / "manifest.json"
    event_path = directory / "events.jsonl"
    output_path = directory / "last-message.txt"

    manifest = {
        "schema_version": 1,
        "execution_id": execution_id,
        "harness_id": "codex",
        "state": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "process_id": 12345,
        "process_identity": "987654321",
        "native_session_id": session_id,
    }
    manifest_path.write_text(
        json.dumps(manifest), encoding="utf-8"
    )

    lines = []
    if warning:
        lines.append("Warning: Codex diagnostic preamble")
    lines.extend(json.dumps(event) for event in events)
    content = "\n".join(lines)
    if not partial:
        content += "\n"
    event_path.write_text(content, encoding="utf-8")
    output_path.write_text("Recovered Codex response", encoding="utf-8")

    monkeypatch.setattr(
        codex_module, "_execution_data_root", lambda: tmp_path
    )
    return execution_id, manifest_path


def _valid_events(session_id="codex-session-recovery-test"):
    return [
        {"type": "thread.started", "thread_id": session_id},
        {
            "type": "turn.completed",
            "usage": {"input_tokens": 10, "output_tokens": 20},
        },
    ]


def test_recovers_completed_turn_without_fabricating_native_exit_code(
    tmp_path, monkeypatch
):
    execution_id, manifest_path = _make_execution(
        tmp_path, monkeypatch, _valid_events(), warning=True
    )

    adapter = CodexAdapter()
    result = adapter.get_result(execution_id)

    assert result.status == "succeeded"
    assert result.output == "Recovered Codex response"
    assert result.metadata["native_exit_code"] == "unknown"
    assert result.metadata["completion_evidence"] == "turn.completed_event"
    assert "exit code is unknown" in result.diagnostic

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state"] == "succeeded"
    assert manifest["return_code"] is None
    assert manifest["turn_completed"] is True
    assert manifest["turn_failed"] is False
    assert manifest["completion_source"] == "codex_turn_event_recovery"
    assert manifest["native_exit_confirmed"] is False

    # A second read must use the persisted terminal result, not recover again.
    second = adapter.get_result(execution_id)
    assert second.status == "succeeded"
    assert second.metadata["native_exit_code"] == "unknown"


@pytest.mark.parametrize(
    "events",
    [
        [
            {"type": "thread.started", "thread_id": "wrong-session"},
            {"type": "turn.completed", "usage": {}},
        ],
        [
            {"type": "thread.started", "thread_id": "codex-session-recovery-test"},
            {"type": "turn.failed", "error": "failed"},
        ],
        [
            {"type": "turn.completed", "usage": {}},
        ],
        [
            {"type": "thread.started", "thread_id": "codex-session-recovery-test"},
        ],
        [
            {"type": "thread.started", "thread_id": "codex-session-recovery-test"},
            {"type": "turn.completed", "usage": {}},
            {"type": "turn.completed", "usage": {}},
        ],
    ],
)
def test_rejects_invalid_or_contradictory_event_evidence(
    tmp_path, monkeypatch, events
):
    execution_id, manifest_path = _make_execution(
        tmp_path, monkeypatch, events
    )

    adapter = CodexAdapter()
    with pytest.raises(HarnessExecutionError):
        adapter.get_result(execution_id)

    # Failed evidence must not be converted into a successful terminal record.
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state"] == "running"


def test_rejects_malformed_json_after_jsonl_begins(tmp_path, monkeypatch):
    execution_id, manifest_path = _make_execution(
        tmp_path,
        monkeypatch,
        _valid_events(),
    )
    event_path = manifest_path.parent / "events.jsonl"
    event_path.write_text(
        "\n".join([
            json.dumps(_valid_events()[0]),
            "not-json",
            json.dumps(_valid_events()[1]),
        ]) + "\n",
        encoding="utf-8",
    )

    with pytest.raises(HarnessExecutionError, match="malformed JSON"):
        CodexAdapter().get_result(execution_id)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state"] == "running"


def test_rejects_incomplete_trailing_jsonl_record(tmp_path, monkeypatch):
    execution_id, manifest_path = _make_execution(
        tmp_path,
        monkeypatch,
        _valid_events(),
        partial=True,
    )

    with pytest.raises(HarnessExecutionError, match="incomplete record"):
        CodexAdapter().get_result(execution_id)

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["state"] == "running"



def test_credential_bearing_interrupted_execution_is_not_reattached(
    tmp_path, monkeypatch
):
    execution_id, manifest_path = _make_execution(
        tmp_path, monkeypatch, _valid_events()
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["credential_bearing"] = True
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    with pytest.raises(
        HarnessExecutionError,
        match="Credential-bearing Codex execution cannot be reattached",
    ):
        CodexAdapter()._reattach(execution_id)

    # Interrupted managed-secret runs remain unresolved, never silently resumed.
    unchanged = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert unchanged["state"] == "running"



def test_completed_credential_execution_recovers_only_redacted_event_output(
    tmp_path, monkeypatch
):
    events = [
        {"type": "thread.started", "thread_id": "codex-session-recovery-test"},
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "safe [REDACTED] result"},
        },
        {"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 2}},
    ]
    execution_id, manifest_path = _make_execution(
        tmp_path, monkeypatch, events
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["credential_bearing"] = True
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (manifest_path.parent / "last-message.txt").unlink()

    result = CodexAdapter().get_result(execution_id)

    assert result.status == "succeeded"
    assert result.output == "safe [REDACTED] result"
    assert "secret" not in result.output
