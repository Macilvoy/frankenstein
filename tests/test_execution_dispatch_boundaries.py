
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.orchestrator.models import ExecutionAttempt, AttemptStatus
from core.credentials.delivery import HarnessCredentialCapabilities
from core.credentials.leases import CredentialLease
from core.credentials.preparation import prepare_credential_delivery
from core.credentials.providers import CredentialValue
from integrations.contracts import HarnessExecutionRequest
from integrations.execution import (
    HarnessExecutionCoordinator,
    HarnessExecutionCoordinatorError,
)


TASK_ID = "task-dispatch-test"
ATTEMPT_ID = "attempt-dispatch-test"
HARNESS_ID = "fake-harness"


def make_request():
    return HarnessExecutionRequest(
        task_id=TASK_ID,
        attempt_id=ATTEMPT_ID,
        role_id="implementation",
        prompt="Perform an isolated test operation.",
        metadata={"harness_id": HARNESS_ID},
    )


def make_attempt(metadata=None):
    return ExecutionAttempt(
        task_id=TASK_ID,
        id=ATTEMPT_ID,
        status=AttemptStatus.QUEUED,
        harness_id=HARNESS_ID,
        metadata=dict(metadata or {}),
    )


class FakeRepository:
    def __init__(self, attempt, fail_on_update=()):
        self.attempt = attempt
        self.fail_on_update = set(fail_on_update)
        self.update_calls = []
        self.get_calls = []

    def get_attempts(self, task_id):
        self.get_calls.append(task_id)
        return [self.attempt]

    def update_attempt(self, attempt, *, expected_status, actor):
        call_number = len(self.update_calls) + 1
        self.update_calls.append(
            (attempt, expected_status, actor)
        )

        if call_number in self.fail_on_update:
            raise RuntimeError("simulated persistence failure")

        if self.attempt.status != expected_status:
            raise RuntimeError("unexpected persisted attempt status")

        self.attempt = attempt


class FakeAdapter:
    identifier = HARNESS_ID

    def __init__(
        self,
        *,
        execution=None,
        start_error=None,
        cancel_error=None,
    ):
        self.execution = execution or SimpleNamespace(
            execution_id="fake-execution-1",
            native_session_id="fake-session-1",
            metadata={},
        )
        self.start_error = start_error
        self.cancel_error = cancel_error
        self.start_calls = []
        self.cancel_calls = []

    def start(self, request):
        self.start_calls.append(request)
        if self.start_error is not None:
            raise self.start_error
        return self.execution

    def cancel(self, execution_id):
        self.cancel_calls.append(execution_id)
        if self.cancel_error is not None:
            raise self.cancel_error
        return True


class FakeRegistry:
    def __init__(self, adapter):
        self.adapter = adapter
        self.lookup_calls = []

    def get_adapter(self, harness_id):
        self.lookup_calls.append(harness_id)
        return self.adapter


def make_coordinator(
    attempt,
    adapter=None,
    *,
    fail_on_update=(),
    credential_validator=None,
):
    adapter = adapter or FakeAdapter()
    repository = FakeRepository(
        attempt,
        fail_on_update=fail_on_update,
    )
    registry = FakeRegistry(adapter)

    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=registry,
        credential_validator=credential_validator,
    )

    return coordinator, repository, registry, adapter


@pytest.mark.parametrize(
    "dispatch_state",
    ["starting", "started", "ambiguous"],
)
def test_existing_dispatch_state_blocks_redispatch(dispatch_state):
    attempt = make_attempt({
        "dispatch_state": dispatch_state,
        "preserved_marker": "keep",
    })
    coordinator, repository, registry, adapter = make_coordinator(
        attempt
    )

    with pytest.raises(HarnessExecutionCoordinatorError):
        coordinator.start(make_request())

    assert adapter.start_calls == []
    assert repository.update_calls == []
    assert repository.attempt is attempt
    assert repository.attempt.metadata["dispatch_state"] == dispatch_state
    assert repository.attempt.metadata["preserved_marker"] == "keep"


def test_adapter_start_exception_persists_ambiguity():
    adapter = FakeAdapter(
        start_error=TimeoutError("simulated uncertain dispatch")
    )
    attempt = make_attempt({"existing_marker": "preserve"})
    coordinator, repository, _, _ = make_coordinator(
        attempt,
        adapter,
    )

    with pytest.raises(
        HarnessExecutionCoordinatorError,
        match="ambiguous",
    ):
        coordinator.start(make_request())

    assert len(adapter.start_calls) == 1
    assert len(repository.update_calls) == 2
    assert repository.attempt.status == AttemptStatus.QUEUED
    assert repository.attempt.metadata["dispatch_state"] == "ambiguous"
    assert repository.attempt.metadata["dispatch_error_type"] == "TimeoutError"
    assert repository.attempt.metadata["existing_marker"] == "preserve"
    assert repository.attempt.metadata["dispatch_requested_at"]
    assert repository.attempt.metadata["dispatch_ambiguous_at"]


def test_missing_execution_id_persists_ambiguity():
    adapter = FakeAdapter(
        execution=SimpleNamespace(
            execution_id=None,
            native_session_id=None,
            metadata={},
        )
    )
    attempt = make_attempt()
    coordinator, repository, _, _ = make_coordinator(
        attempt,
        adapter,
    )

    with pytest.raises(
        HarnessExecutionCoordinatorError,
        match="no execution ID",
    ):
        coordinator.start(make_request())

    assert len(adapter.start_calls) == 1
    assert len(repository.update_calls) == 2
    assert repository.attempt.status == AttemptStatus.QUEUED
    assert repository.attempt.metadata["dispatch_state"] == "ambiguous"
    assert (
        repository.attempt.metadata["dispatch_error_type"]
        == "MissingExecutionIdentifier"
    )


def test_dispatch_intent_persistence_failure_prevents_start():
    attempt = make_attempt()
    coordinator, repository, _, adapter = make_coordinator(
        attempt,
        fail_on_update={1},
    )

    with pytest.raises(
        HarnessExecutionCoordinatorError,
        match="Could not persist dispatch intent",
    ):
        coordinator.start(make_request())

    assert len(repository.update_calls) == 1
    assert adapter.start_calls == []
    assert repository.attempt is attempt
    assert repository.attempt.metadata == {}


def test_ambiguity_persistence_failure_does_not_retry():
    adapter = FakeAdapter(
        start_error=TimeoutError("uncertain dispatch")
    )
    attempt = make_attempt()
    coordinator, repository, _, _ = make_coordinator(
        attempt,
        adapter,
        fail_on_update={2},
    )

    with pytest.raises(
        HarnessExecutionCoordinatorError,
        match="could not be persisted",
    ):
        coordinator.start(make_request())

    assert len(adapter.start_calls) == 1
    assert len(repository.update_calls) == 2

    # The successfully persisted dispatch intent remains as evidence.
    assert repository.attempt.metadata["dispatch_state"] == "starting"


def test_missing_id_ambiguity_persistence_failure_preserves_intent():
    adapter = FakeAdapter(
        execution=SimpleNamespace(
            execution_id="",
            native_session_id=None,
            metadata={},
        )
    )
    attempt = make_attempt()
    coordinator, repository, _, _ = make_coordinator(
        attempt,
        adapter,
        fail_on_update={2},
    )

    with pytest.raises(
        HarnessExecutionCoordinatorError,
        match="could not be persisted",
    ):
        coordinator.start(make_request())

    assert len(adapter.start_calls) == 1
    assert repository.attempt.metadata["dispatch_state"] == "starting"


def test_running_state_persistence_failure_attempts_cancellation():
    adapter = FakeAdapter()
    attempt = make_attempt()
    coordinator, repository, _, _ = make_coordinator(
        attempt,
        adapter,
        fail_on_update={2},
    )

    with pytest.raises(
        HarnessExecutionCoordinatorError,
        match="cancellation was attempted",
    ):
        coordinator.start(make_request())

    assert len(adapter.start_calls) == 1
    assert adapter.cancel_calls == ["fake-execution-1"]
    assert len(repository.update_calls) == 2

    # The dispatch intent is retained; the original queued attempt
    # must not be mistaken for a definitely undispatched attempt.
    assert repository.attempt.metadata["dispatch_state"] == "starting"


def test_successful_dispatch_persists_execution_identity():
    adapter = FakeAdapter()
    attempt = make_attempt({"existing_marker": "preserve"})
    coordinator, repository, _, _ = make_coordinator(
        attempt,
        adapter,
    )

    result = coordinator.start(make_request())

    assert result is adapter.execution
    assert len(adapter.start_calls) == 1
    assert adapter.cancel_calls == []
    assert len(repository.update_calls) == 2

    persisted = repository.attempt
    assert persisted.status == AttemptStatus.RUNNING
    assert persisted.metadata["dispatch_state"] == "started"
    assert persisted.metadata["harness_execution_id"] == "fake-execution-1"
    assert persisted.metadata["native_session_id"] == "fake-session-1"
    assert persisted.metadata["existing_marker"] == "preserve"


def test_successful_dispatch_persists_content_free_request_delivery_evidence():
    adapter = FakeAdapter(
        execution=SimpleNamespace(
            execution_id="fake-execution-delivery",
            native_session_id="fake-session-delivery",
            metadata={
                "frank_request_delivery_version": "1",
                "frank_request_delivery_sha256": "a" * 64,
                "frank_request_delivery_context_entries": "2",
            },
        )
    )
    coordinator, repository, _, _ = make_coordinator(make_attempt(), adapter)

    coordinator.start(make_request())

    metadata = repository.attempt.metadata
    assert metadata["frank_request_delivery_version"] == "1"
    assert metadata["frank_request_delivery_sha256"] == "a" * 64
    assert metadata["frank_request_delivery_context_entries"] == "2"
    assert "prompt" not in metadata
    assert "context_content" not in metadata


def test_successful_dispatch_uses_persisted_harness_assignment():
    attempt = make_attempt()
    request = HarnessExecutionRequest(
        task_id=TASK_ID,
        attempt_id=ATTEMPT_ID,
        role_id="implementation",
        prompt="Test persisted harness assignment.",
        metadata={},
    )
    coordinator, repository, registry, adapter = make_coordinator(
        attempt
    )

    result = coordinator.start(request)

    assert result is adapter.execution
    assert registry.lookup_calls == [HARNESS_ID]
    assert repository.attempt.harness_id == HARNESS_ID
    assert repository.attempt.status == AttemptStatus.RUNNING



def test_adapter_execution_identity_mismatch_persists_ambiguity_and_cancels():
    attempt = make_attempt()
    adapter = FakeAdapter()
    coordinator, repository, _, _ = make_coordinator(attempt, adapter)
    request = replace(make_request(), execution_id="expected-execution-id")

    with pytest.raises(
        HarnessExecutionCoordinatorError,
        match="identity is mismatched",
    ):
        coordinator.start(request)

    assert adapter.cancel_calls == ["fake-execution-1"]
    assert repository.attempt.metadata["dispatch_state"] == "ambiguous"
    assert (
        repository.attempt.metadata["dispatch_error_type"]
        == "ExecutionIdentityMismatch"
    )


def test_unverified_adapter_credential_delivery_is_rejected_before_dispatch():
    secret = "coordinator-managed-secret"
    lease = CredentialLease(
        execution_id="coordinator-credential-execution",
        harness_id=HARNESS_ID,
        credentials={"token": CredentialValue(secret)},
        allowed_credential_ids=frozenset({"token"}),
    )
    capabilities = HarnessCredentialCapabilities(
        harness_id=HARNESS_ID,
        supported_methods=frozenset({"environment"}),
        environment_allowlist=frozenset({"TEST_TOKEN"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    delivery = prepare_credential_delivery(
        lease=lease,
        capabilities=capabilities,
        method="environment",
        credential_ids=("token",),
        environment_bindings={"token": "TEST_TOKEN"},
    )
    request = replace(
        make_request(),
        execution_id="coordinator-credential-execution",
        prepared_credentials=delivery,
    )
    attempt = make_attempt()
    coordinator, repository, _, adapter = make_coordinator(attempt)

    with pytest.raises(
        HarnessExecutionCoordinatorError,
        match="verified model-isolated",
    ):
        coordinator.start(request)

    assert lease.closed
    assert adapter.start_calls == []
    assert repository.update_calls == []
    assert repository.attempt is attempt



def test_successful_dispatch_persists_only_validated_content_free_context_telemetry():
    request = replace(
        make_request(),
        metadata={
            "harness_id": HARNESS_ID,
            "context_engine": {
                "execution_role": "implementer",
                "preparation_ms": 23.5,
                "token_budget": 32000,
                "item_count": 5,
                "estimated_tokens": 12000,
                "original_estimated_tokens": 18000,
                "omitted_items": 2,
                "compressed_items": 1,
                "compression_tokens_saved": 3000,
                "compression_ms": 12.5,
                "optimization_ms": 7.25,
                "budget_exceeded": False,
                "retrieved_file_count": 3,
                "retrieved_bytes": 8192,
                "cache_hits": 4,
                "providers": ({
                    "category": "memory",
                    "status": "success",
                    "required": False,
                    "records_received": 2,
                    "records_admitted": 1,
                    "records_rejected_scope": 1,
                    "records_rejected_invalid": 0,
                },),
                "raw_content": "must never be persisted",
            },
        },
    )
    coordinator, repository, _, _ = make_coordinator(make_attempt())

    coordinator.start(request)

    telemetry = repository.attempt.metadata["context_engine"]
    assert telemetry["execution_role"] == "implementer"
    assert telemetry["preparation_ms"] == 23.5
    assert telemetry["token_budget"] == 32000
    assert telemetry["estimated_tokens"] == 12000
    assert telemetry["optimization_ms"] == 7.25
    assert telemetry["retrieved_file_count"] == 3
    assert telemetry["providers"] == [{
        "category": "memory",
        "status": "success",
        "required": False,
        "records_received": 2,
        "records_admitted": 1,
        "records_rejected_scope": 1,
        "records_rejected_invalid": 0,
    }]
    assert "raw_content" not in telemetry
    assert "must never be persisted" not in repr(repository.attempt.metadata)


def test_malformed_context_telemetry_is_ignored_without_blocking_dispatch():
    request = replace(
        make_request(),
        metadata={
            "harness_id": HARNESS_ID,
            "context_engine": {
                "item_count": "not-an-integer",
                "raw_content": "private context",
            },
        },
    )
    coordinator, repository, _, adapter = make_coordinator(make_attempt())

    result = coordinator.start(request)

    assert result is adapter.execution
    assert "context_engine" not in repository.attempt.metadata
