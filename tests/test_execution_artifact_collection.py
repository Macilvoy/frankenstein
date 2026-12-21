from __future__ import annotations

import hashlib
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from core.orchestrator.models import AttemptStatus, ExecutionAttempt
from core.orchestrator.service import OrchestrationService
from integrations.artifacts import (
    ArtifactRedactionResult,
    HarnessArtifact,
)
from integrations.contracts import HarnessExecutionResult
from integrations.execution import HarnessExecutionCoordinator


class Resolver:
    def authorize_request(self, request):
        assert request.project_id == "project-a"


class ArtifactRepository:
    def __init__(self, attempt):
        self.attempt = attempt
        self.saved = []
        self.updates = []

    def get_attempts(self, task_id):
        return [self.attempt]

    def update_attempt(self, attempt, *, expected_status, actor):
        assert self.attempt.status == expected_status
        self.updates.append((expected_status, attempt.status))
        self.attempt = attempt

    def save_execution_artifacts(self, task_id, attempt_id, artifacts, *, status):
        assert status == self.attempt.status
        self.saved.append((task_id, attempt_id, artifacts, status))


class ArtifactAdapter:
    identifier = "codex"

    def __init__(self, *, fail_read=False):
        self.fail_read = fail_read
        self.list_calls = 0
        self.read_calls = 0
        self.content = b"private token = secret-value"
        digest = hashlib.sha256(self.content).hexdigest()
        self.artifact = HarnessArtifact.identify(
            "result.txt", "text/plain", len(self.content), digest
        )

    def get_result(self, execution_id):
        return HarnessExecutionResult(
            execution_id=execution_id, status="succeeded", output="completed"
        )

    def list_artifacts(self, execution_id):
        self.list_calls += 1
        return (self.artifact,)

    def read_artifact(self, execution_id, artifact_id):
        self.read_calls += 1
        if self.fail_read:
            raise OSError("native path and private details must not escape")
        assert artifact_id == self.artifact.artifact_id
        return self.content


class Registry:
    def __init__(self, adapter):
        self.adapter = adapter

    def get_adapter(self, harness_id):
        return self.adapter


class Redactor:
    def __init__(self, *, verified=True):
        self.verified = verified

    def redact_artifact(self, artifact, content):
        safe = content.replace(b"secret-value", b"[REDACTED]")
        return ArtifactRedactionResult(safe, self.verified)


def make_coordinator(*, redactor=None, fail_read=False):
    task_id, attempt_id = str(uuid4()), str(uuid4())
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.RUNNING,
        started_at=datetime.now(timezone.utc),
        role_id="implementation",
        harness_id="codex",
        model_id="test-model",
        metadata={"harness_execution_id": "native-execution"},
    )
    repository = ArtifactRepository(attempt)
    adapter = ArtifactAdapter(fail_read=fail_read)
    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=Registry(adapter),
        artifact_redactor=redactor,
    )
    return task_id, attempt_id, repository, adapter, coordinator


def test_terminal_poll_persists_only_verified_redacted_artifact_bytes():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )

    result = coordinator.poll(task_id, attempt_id)

    assert result.status == "succeeded"
    assert repository.attempt.status == AttemptStatus.SUCCEEDED
    assert repository.attempt.metadata["artifact_collection_state"] == "stored"
    assert len(repository.saved) == 1
    stored = repository.saved[0][2]
    assert len(stored) == 1
    artifact, content = stored[0]
    assert b"secret-value" not in content
    assert b"[REDACTED]" in content
    assert artifact.sha256 == hashlib.sha256(content).hexdigest()
    assert artifact.artifact_id != adapter.artifact.artifact_id


def test_missing_artifact_redactor_blocks_persistence_without_failing_execution():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator()

    result = coordinator.poll(task_id, attempt_id)

    assert result.status == "succeeded"
    assert repository.attempt.status == AttemptStatus.SUCCEEDED
    assert repository.attempt.metadata["artifact_collection_state"] == "blocked"
    assert repository.attempt.metadata["artifact_collection_failure_type"] == (
        "ArtifactRedactorUnavailable"
    )
    assert repository.saved == []


def test_unverified_redaction_persists_no_part_of_artifact_set():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor(verified=False)
    )

    result = coordinator.poll(task_id, attempt_id)

    assert result.status == "succeeded"
    assert repository.saved == []
    assert repository.attempt.metadata["artifact_collection_state"] == "failed"
    assert repository.attempt.metadata["artifact_collection_failure_type"] == "ValueError"


def test_artifact_read_failure_is_isolated_and_does_not_persist_partial_set():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor(), fail_read=True
    )

    result = coordinator.poll(task_id, attempt_id)

    assert result.status == "succeeded"
    assert repository.saved == []
    assert repository.attempt.metadata["artifact_collection_state"] == "failed"
    assert repository.attempt.metadata["artifact_collection_failure_type"] == "OSError"
    assert "native path" not in repr(repository.attempt.metadata)


def test_repeated_terminal_poll_does_not_collect_or_persist_twice():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )

    coordinator.poll(task_id, attempt_id)
    coordinator.poll(task_id, attempt_id)

    assert adapter.list_calls == 1
    assert adapter.read_calls == 1
    assert len(repository.saved) == 1


def test_service_artifact_methods_authorize_task_before_repository_access():
    task_id = str(uuid4())
    task = SimpleNamespace(
        id=task_id,
        request=SimpleNamespace(project_id="project-a"),
    )
    calls = []

    class TaskRepository:
        def get_task(self, requested):
            assert requested == task_id
            return task

        def list_execution_artifacts(self, requested_task, requested_attempt):
            calls.append(("list", requested_task, requested_attempt))
            return ()

        def get_execution_artifact(self, requested_task, requested_attempt, artifact_id):
            calls.append(("read", requested_task, requested_attempt, artifact_id))
            return None

    service = OrchestrationService(
        task_repository=TaskRepository(),
        project_authorization_resolver=Resolver(),
    )

    assert service.list_task_artifacts(task_id, "attempt-a") == ()
    assert service.get_task_artifact(task_id, "attempt-a", "artifact-a") is None
    assert calls == [
        ("list", task_id, "attempt-a"),
        ("read", task_id, "attempt-a", "artifact-a"),
    ]


def test_artifact_listing_failure_is_isolated_from_terminal_result():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )

    def fail_listing(execution_id):
        raise OSError("native directory path must not be recorded")

    adapter.list_artifacts = fail_listing
    result = coordinator.poll(task_id, attempt_id)

    assert result.status == "succeeded"
    assert repository.saved == []
    assert repository.attempt.metadata["artifact_collection_state"] == "failed"
    assert repository.attempt.metadata["artifact_collection_failure_type"] == "OSError"
    assert "native directory path" not in repr(repository.attempt.metadata)


def test_late_artifact_read_failure_prevents_partial_set_persistence():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )
    second_content = b"second deliverable"
    second_digest = hashlib.sha256(second_content).hexdigest()
    second = HarnessArtifact.identify(
        "second.txt", "text/plain", len(second_content), second_digest
    )
    adapter.list_artifacts = lambda execution_id: (adapter.artifact, second)
    original_read = adapter.read_artifact

    def read_with_late_failure(execution_id, artifact_id):
        if artifact_id == second.artifact_id:
            raise OSError("second read failed")
        return original_read(execution_id, artifact_id)

    adapter.read_artifact = read_with_late_failure
    result = coordinator.poll(task_id, attempt_id)

    assert result.status == "succeeded"
    assert repository.saved == []
    assert repository.attempt.metadata["artifact_collection_state"] == "failed"
    assert repository.attempt.metadata["artifact_collection_failure_type"] == "OSError"


class _ExecutionSecretRedactor:
    def __init__(self, secret):
        self.secret = secret
        self.closed = False

    def redact_text(self, value):
        assert not self.closed
        return value.replace(self.secret, "[REDACTED]")

    def abort(self):
        self.closed = True
        self.secret = ""


def test_managed_secret_redactor_remains_live_through_text_artifact_collection():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )
    secret_redactor = _ExecutionSecretRedactor("secret-value")
    coordinator._output_redactors["native-execution"] = secret_redactor

    coordinator.poll(task_id, attempt_id)

    assert repository.attempt.metadata["artifact_collection_state"] == "stored"
    assert b"secret-value" not in repository.saved[0][2][0][1]
    assert b"[REDACTED]" in repository.saved[0][2][0][1]
    assert secret_redactor.closed is True
    assert "native-execution" not in coordinator._output_redactors


def test_managed_secret_redactor_rejects_binary_artifacts_fail_closed():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )
    secret_redactor = _ExecutionSecretRedactor("secret-value")
    coordinator._output_redactors["native-execution"] = secret_redactor
    adapter.artifact = HarnessArtifact.identify(
        "result.pdf", "application/pdf", len(adapter.content),
        hashlib.sha256(adapter.content).hexdigest()
    )

    coordinator.poll(task_id, attempt_id)

    assert repository.saved == []
    assert repository.attempt.metadata["artifact_collection_state"] == "failed"
    assert repository.attempt.metadata["artifact_collection_failure_type"] == "ValueError"
    assert secret_redactor.closed is True


def test_execution_secret_redactor_is_cleared_after_artifact_collection_failure():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor(), fail_read=True
    )
    secret_redactor = _ExecutionSecretRedactor("secret-value")
    coordinator._output_redactors["native-execution"] = secret_redactor

    coordinator.poll(task_id, attempt_id)

    assert repository.attempt.metadata["artifact_collection_state"] == "failed"
    assert secret_redactor.closed is True
    assert secret_redactor.secret == ""
    assert "native-execution" not in coordinator._output_redactors


def test_recovered_credentialed_execution_blocks_without_live_secret_redactor():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )
    repository.attempt = replace(
        repository.attempt,
        metadata={
            **repository.attempt.metadata,
            "managed_secret_artifact_redaction_required": True,
        },
    )

    coordinator.poll(task_id, attempt_id)

    assert repository.saved == []
    assert repository.attempt.metadata["artifact_collection_state"] == "blocked"
    assert repository.attempt.metadata["artifact_collection_failure_type"] == (
        "ManagedSecretRedactorUnavailable"
    )


def test_managed_credential_json_artifact_is_redacted_before_deployment_redactor():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )
    adapter.content = b'{"api_key":"secret-value","nested":["secret-value"]}'
    adapter.artifact = HarnessArtifact.identify(
        "result.json", "application/json", len(adapter.content),
        hashlib.sha256(adapter.content).hexdigest(),
    )
    secret_redactor = _ExecutionSecretRedactor("secret-value")
    coordinator._output_redactors["native-execution"] = secret_redactor

    coordinator.poll(task_id, attempt_id)

    assert repository.attempt.metadata["artifact_collection_state"] == "stored"
    safe_content = repository.saved[0][2][0][1]
    assert b"secret-value" not in safe_content
    assert b"[REDACTED]" in safe_content
    assert secret_redactor.closed is True



def test_managed_credential_xml_artifact_is_redacted_before_deployment_redactor():
    task_id, attempt_id, repository, adapter, coordinator = make_coordinator(
        redactor=Redactor()
    )
    adapter.content = b'<report token="secret-value"><message>secret-value</message></report>'
    adapter.artifact = HarnessArtifact.identify(
        "result.xml", "application/xml", len(adapter.content),
        hashlib.sha256(adapter.content).hexdigest(),
    )
    secret_redactor = _ExecutionSecretRedactor("secret-value")
    coordinator._output_redactors["native-execution"] = secret_redactor

    coordinator.poll(task_id, attempt_id)

    assert repository.attempt.metadata["artifact_collection_state"] == "stored"
    safe_content = repository.saved[0][2][0][1]
    assert b"secret-value" not in safe_content
    assert b"[REDACTED]" in safe_content
    assert secret_redactor.closed is True
