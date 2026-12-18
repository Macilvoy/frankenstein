from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from core.orchestrator.models import ExecutionAttempt, AttemptStatus
from integrations.execution import (
    HarnessExecutionCoordinator,
    HarnessExecutionCoordinatorError,
)


TASK_ID = "task-reconciliation-test"
ATTEMPT_ID = "attempt-reconciliation-test"
HARNESS_ID = "fake-harness"


def make_attempt(status=AttemptStatus.RUNNING, metadata=None):
    return ExecutionAttempt(
        task_id=TASK_ID,
        id=ATTEMPT_ID,
        status=status,
        harness_id=HARNESS_ID,
        started_at=datetime.now(timezone.utc),
        metadata=dict(metadata or {
            "harness_execution_id": "execution-test-1",
            "dispatch_state": "started",
        }),
    )


class FakeRepository:
    def __init__(self, attempt, fail_on_update=False):
        self.attempt = attempt
        self.fail_on_update = fail_on_update
        self.get_calls = []
        self.update_calls = []

    def get_attempts(self, task_id):
        self.get_calls.append(task_id)
        return [self.attempt]

    def update_attempt(self, attempt, *, expected_status, actor):
        self.update_calls.append((attempt, expected_status, actor))
        if self.fail_on_update:
            raise RuntimeError("simulated persistence failure")
        if self.attempt.status != expected_status:
            raise RuntimeError("unexpected persisted status")
        self.attempt = attempt


class FakeAdapter:
    identifier = HARNESS_ID

    def __init__(self, result=None, cancel_result=True, get_error=None,
                 cancel_error=None):
        self.result = result or SimpleNamespace(status="running")
        self.cancel_result = cancel_result
        self.get_error = get_error
        self.cancel_error = cancel_error
        self.get_calls = []
        self.cancel_calls = []

    def get_result(self, execution_id):
        self.get_calls.append(execution_id)
        if self.get_error:
            raise self.get_error
        return self.result

    def cancel(self, execution_id):
        self.cancel_calls.append(execution_id)
        if self.cancel_error:
            raise self.cancel_error
        return self.cancel_result


class FakeRegistry:
    def __init__(self, adapter):
        self.adapter = adapter
        self.calls = []

    def get_adapter(self, harness_id):
        self.calls.append(harness_id)
        return self.adapter


def build(attempt=None, *, result=None, fail_on_update=False,
          get_error=None, cancel_result=True, cancel_error=None):
    attempt = attempt or make_attempt()
    adapter = FakeAdapter(
        result=result,
        get_error=get_error,
        cancel_result=cancel_result,
        cancel_error=cancel_error,
    )
    repository = FakeRepository(attempt, fail_on_update=fail_on_update)
    registry = FakeRegistry(adapter)
    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=registry,
    )
    return coordinator, repository, registry, adapter


def test_poll_running_result_does_not_mutate_attempt():
    coordinator, repository, _, adapter = build(
        result=SimpleNamespace(status="running")
    )
    original = repository.attempt

    result = coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert result.status == "running"
    assert adapter.get_calls == ["execution-test-1"]
    assert repository.update_calls == []
    assert repository.attempt is original


@pytest.mark.parametrize(
    ("raw_status", "expected"),
    [
        ("succeeded", AttemptStatus.SUCCEEDED),
        ("success", AttemptStatus.SUCCEEDED),
        ("completed", AttemptStatus.SUCCEEDED),
        ("failed", AttemptStatus.FAILED),
        ("error", AttemptStatus.FAILED),
        ("interrupted", AttemptStatus.INTERRUPTED),
        ("cancelled", AttemptStatus.CANCELLED),
        ("canceled", AttemptStatus.CANCELLED),
    ],
)
def test_poll_persists_terminal_status_and_reconciliation_metadata(
    raw_status, expected
):
    result = SimpleNamespace(
        status=raw_status,
        finished_at=datetime.now(timezone.utc),
        error_category="provider_error",
        output="output must not be persisted",
    )
    coordinator, repository, _, _ = build(result=result)

    returned = coordinator.poll(TASK_ID, ATTEMPT_ID, actor="test-worker")

    updated = repository.attempt
    assert returned is result
    assert updated.status == expected
    assert updated.finished_at is not None
    assert updated.metadata["last_native_status"] == raw_status
    assert updated.metadata["last_reconciled_at"]
    assert updated.metadata["native_finished_at"]
    assert updated.failure_category == (
        "provider_error" if expected == AttemptStatus.FAILED else None
    )
    assert "output" not in updated.metadata
    assert repository.update_calls[0][1] == AttemptStatus.RUNNING
    assert repository.update_calls[0][2] == "test-worker"


def test_poll_persists_running_transition():
    attempt = make_attempt(AttemptStatus.QUEUED)
    coordinator, repository, _, _ = build(
        attempt,
        result=SimpleNamespace(status="running"),
    )

    coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert repository.attempt.status == AttemptStatus.RUNNING
    assert repository.attempt.metadata["last_native_status"] == "running"
    assert repository.attempt.finished_at is None


def test_poll_accepts_matching_terminal_result_without_mutation():
    attempt = make_attempt(AttemptStatus.SUCCEEDED)
    coordinator, repository, _, adapter = build(
        attempt,
        result=SimpleNamespace(status="completed"),
    )

    result = coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert result.status == "completed"
    assert adapter.get_calls == ["execution-test-1"]
    assert repository.update_calls == []


def test_poll_rejects_conflicting_terminal_result():
    attempt = make_attempt(AttemptStatus.SUCCEEDED)
    coordinator, repository, _, _ = build(
        attempt,
        result=SimpleNamespace(status="failed"),
    )

    with pytest.raises(HarnessExecutionCoordinatorError, match="conflicts"):
        coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert repository.update_calls == []


def test_poll_rejects_running_to_queued_regression():
    coordinator, repository, _, _ = build(
        result=SimpleNamespace(status="queued")
    )

    with pytest.raises(HarnessExecutionCoordinatorError, match="regressive"):
        coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert repository.update_calls == []


@pytest.mark.parametrize("status", [None, 42, "unknown", ""])
def test_poll_rejects_invalid_or_unsupported_status(status):
    coordinator, repository, _, _ = build(
        result=SimpleNamespace(status=status)
    )

    with pytest.raises(HarnessExecutionCoordinatorError):
        coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert repository.update_calls == []


def test_poll_rejects_missing_execution_identity():
    attempt = make_attempt(metadata={"dispatch_state": "started"})
    coordinator, _, registry, _ = build(attempt)

    with pytest.raises(HarnessExecutionCoordinatorError, match="identity"):
        coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert registry.calls == []


def test_poll_wraps_adapter_lookup_failure():
    coordinator, repository, _, _ = build(
        get_error=TimeoutError("adapter unavailable")
    )

    with pytest.raises(HarnessExecutionCoordinatorError, match="lookup failed"):
        coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert repository.update_calls == []


def test_poll_propagates_persistence_failure():
    coordinator, repository, _, _ = build(
        result=SimpleNamespace(status="succeeded"),
        fail_on_update=True,
    )

    with pytest.raises(RuntimeError, match="persistence failure"):
        coordinator.poll(TASK_ID, ATTEMPT_ID)

    assert len(repository.update_calls) == 1


def test_execution_snapshot_exposes_lifecycle_fields_only():
    attempt = make_attempt(metadata={
        "harness_execution_id": "execution-test-1",
        "dispatch_state": "ambiguous",
        "dispatch_error_type": "TimeoutError",
        "native_session_id": "session-1",
        "native_process_id": "1234",
        "native_dispatch_mode": "local",
        "native_manifest_path": "C:/safe/manifest.json",
        "last_native_status": "running",
        "credential_value": "must-not-leak",
        "arbitrary_private_data": "must-not-leak",
    })
    coordinator, _, _, _ = build(attempt)

    snapshot = coordinator.execution_snapshot(TASK_ID, ATTEMPT_ID)

    assert snapshot["task_id"] == TASK_ID
    assert snapshot["attempt_id"] == ATTEMPT_ID
    assert snapshot["status"] == "running"
    assert snapshot["execution_id"] == "execution-test-1"
    assert snapshot["dispatch_state"] == "ambiguous"
    assert snapshot["dispatch_ambiguous"] is True
    assert snapshot["native_session_id"] == "session-1"
    assert snapshot["native_process_id"] == "1234"
    assert snapshot["native_dispatch_mode"] == "local"
    assert snapshot["native_manifest_path"] == "C:/safe/manifest.json"
    assert snapshot["last_native_status"] == "running"
    assert "credential_value" not in snapshot
    assert "arbitrary_private_data" not in snapshot


@pytest.mark.parametrize("dispatch_state", ["starting", "ambiguous"])
def test_reconcile_without_execution_id_blocks_and_does_not_poll(
    dispatch_state,
):
    attempt = make_attempt(metadata={"dispatch_state": dispatch_state})
    coordinator, _, _, adapter = build(attempt)

    snapshot = coordinator.reconcile_attempt(TASK_ID, ATTEMPT_ID)

    assert snapshot["reconciliation_required"] is True
    assert snapshot["dispatch_ambiguous"] is True
    assert "Do not redispatch" in snapshot["diagnostic"]
    assert adapter.get_calls == []


def test_reconcile_definite_dispatch_failure_needs_no_native_poll():
    attempt = make_attempt(
        AttemptStatus.QUEUED,
        {"dispatch_state": "failed"},
    )
    coordinator, _, _, adapter = build(attempt)

    snapshot = coordinator.reconcile_attempt(TASK_ID, ATTEMPT_ID)

    assert snapshot["reconciliation_required"] is False
    assert snapshot["dispatch_ambiguous"] is False
    assert adapter.get_calls == []


def test_reconcile_unexpected_dispatch_state_requires_manual_review():
    attempt = make_attempt(metadata={
        "harness_execution_id": "execution-test-1",
        "dispatch_state": "not_started",
    })
    coordinator, _, _, adapter = build(attempt)

    snapshot = coordinator.reconcile_attempt(TASK_ID, ATTEMPT_ID)

    assert snapshot["reconciliation_required"] is True
    assert "Manual reconciliation" in snapshot["diagnostic"]
    assert adapter.get_calls == []


def test_reconcile_started_execution_polls_and_clears_ambiguity():
    attempt = make_attempt(metadata={
        "harness_execution_id": "execution-test-1",
        "dispatch_state": "started",
    })
    coordinator, repository, _, adapter = build(
        attempt,
        result=SimpleNamespace(status="succeeded"),
    )

    snapshot = coordinator.reconcile_attempt(
        TASK_ID, ATTEMPT_ID, actor="recovery-worker"
    )

    assert adapter.get_calls == ["execution-test-1"]
    assert repository.attempt.status == AttemptStatus.SUCCEEDED
    assert snapshot["status"] == "succeeded"
    assert snapshot["reconciliation_required"] is False
    assert snapshot["dispatch_ambiguous"] is False


def test_reconcile_ambiguous_execution_with_id_polls_existing_execution():
    attempt = make_attempt(metadata={
        "harness_execution_id": "execution-test-1",
        "dispatch_state": "ambiguous",
    })
    coordinator, repository, _, adapter = build(
        attempt,
        result=SimpleNamespace(status="running"),
    )

    snapshot = coordinator.reconcile_attempt(TASK_ID, ATTEMPT_ID)

    assert adapter.get_calls == ["execution-test-1"]
    assert repository.update_calls == []
    assert snapshot["reconciliation_required"] is False
    assert snapshot["dispatch_ambiguous"] is False
    assert snapshot["status"] == "running"


def test_reconcile_does_not_hide_poll_failure():
    attempt = make_attempt()
    coordinator, _, _, _ = build(
        attempt,
        get_error=TimeoutError("native lookup failed"),
    )

    with pytest.raises(HarnessExecutionCoordinatorError, match="lookup failed"):
        coordinator.reconcile_attempt(TASK_ID, ATTEMPT_ID)


def test_cancel_requests_native_cancel_without_mutating_attempt():
    coordinator, repository, _, adapter = build()
    original = repository.attempt

    result = coordinator.cancel(TASK_ID, ATTEMPT_ID)

    assert result is True
    assert adapter.cancel_calls == ["execution-test-1"]
    assert repository.attempt is original
    assert repository.update_calls == []


def test_cancel_returns_false_for_terminal_attempt_without_adapter_lookup():
    attempt = make_attempt(AttemptStatus.SUCCEEDED)
    coordinator, repository, registry, adapter = build(attempt)

    result = coordinator.cancel(TASK_ID, ATTEMPT_ID)

    assert result is False
    assert registry.calls == []
    assert adapter.cancel_calls == []
    assert repository.update_calls == []


def test_cancel_wraps_native_cancellation_failure():
    coordinator, repository, _, adapter = build(
        cancel_error=TimeoutError("cancel outcome uncertain")
    )

    with pytest.raises(HarnessExecutionCoordinatorError, match="cancellation failed"):
        coordinator.cancel(TASK_ID, ATTEMPT_ID)

    assert adapter.cancel_calls == ["execution-test-1"]
    assert repository.update_calls == []


def test_cancel_rejects_missing_native_identity():
    attempt = make_attempt(metadata={"dispatch_state": "starting"})
    coordinator, _, registry, _ = build(attempt)

    with pytest.raises(HarnessExecutionCoordinatorError, match="identity"):
        coordinator.cancel(TASK_ID, ATTEMPT_ID)

    assert registry.calls == []
