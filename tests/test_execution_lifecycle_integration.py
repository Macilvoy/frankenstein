from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from core.orchestrator.models import AttemptStatus, ExecutionAttempt, TaskStatus
from core.credentials.delivery import HarnessCredentialCapabilities
from core.credentials.leases import CredentialLease
from core.credentials.preparation import prepare_credential_delivery
from core.credentials.providers import CredentialValue
from core.orchestrator.workers import WorkerLease
from integrations.contracts import (
    ExecutionRecoveryCapability,
    HarnessExecution,
    HarnessExecutionRequest,
    HarnessExecutionResult,
)
from integrations.execution import HarnessExecutionCoordinator
from integrations.worker import HarnessWorker, HarnessWorkerError
from integrations.worker_service import WorkerService


class MemoryRepository:
    def __init__(self, task, attempt):
        self.task = task
        self.attempt = attempt
        self.update_events = []
        self.results = {}

    def get_task(self, task_id):
        return self.task if str(self.task.id) == str(task_id) else None

    def get_attempts(self, task_id):
        return [self.attempt] if str(self.attempt.task_id) == str(task_id) else []

    def save_execution_result(self, task_id, attempt_id, output, *, status):
        from core.orchestrator.models import TaskExecutionResult
        self.results[str(attempt_id)] = TaskExecutionResult(
            task_id=str(task_id), attempt_id=str(attempt_id),
            status=status, output=output,
        )

    def get_execution_result(self, task_id, attempt_id):
        return self.results.get(str(attempt_id))

    def update_attempt(self, attempt, *, expected_status, actor):
        assert self.attempt.status == expected_status
        self.update_events.append((expected_status, attempt.status, actor))
        self.attempt = attempt


class MemoryOrchestration:
    def __init__(self, lease=None, *, recoverable_lease=None, pending_control=None, repository=None):
        self.lease = lease
        self.repository = repository
        self.recoverable_lease = recoverable_lease
        self.pending_control = pending_control
        self.finalized = []
        self.controls_applied = []
        self.pre_dispatch_failures = []

    def claim_recoverable_task(self, *, worker_id, lease_seconds):
        lease = self.recoverable_lease
        self.recoverable_lease = None
        return lease

    def claim_next_task(self, *, worker_id, lease_seconds):
        if self.lease is None:
            return None
        lease = self.lease
        self.lease = None
        return lease

    def heartbeat(self, lease, *, lease_seconds):
        return lease

    def get_pending_worker_control(self, lease):
        return self.pending_control

    def apply_worker_control(self, lease):
        self.controls_applied.append(lease)
        self.pending_control = None
        return "cancelled"

    def fail_pre_dispatch_execution(self, lease, attempt_id, *, failure_type, actor):
        self.pre_dispatch_failures.append((lease, attempt_id, failure_type, actor))
        if self.repository is not None:
            attempt = self.repository.attempt
            assert str(attempt.id) == str(attempt_id)
            now = datetime.now(timezone.utc)
            self.repository.attempt = replace(
                attempt,
                status=AttemptStatus.FAILED,
                failure_category="pre_dispatch_failure",
                started_at=attempt.started_at or now,
                finished_at=now,
                metadata={
                    **dict(attempt.metadata or {}),
                    "pre_dispatch_failure_type": failure_type,
                },
            )
            self.repository.task.status = TaskStatus.FAILED
        return TaskStatus.FAILED

    def finalize_execution(self, lease, attempt_id, *, actor):
        self.finalized.append((str(lease.task_id), attempt_id, actor))
        return True


class MemoryAdapter:
    identifier = "codex"
    supports_managed_credentials = False
    recovery_capabilities = frozenset({
        ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT,
        ExecutionRecoveryCapability.TERMINAL_STATE_RECONCILIATION,
    })

    def __init__(
        self,
        *,
        result_status="succeeded",
        identifier="codex",
        recovery_capabilities=None,
    ):
        self.identifier = identifier
        if recovery_capabilities is not None:
            self.recovery_capabilities = frozenset(recovery_capabilities)
        self.started = []
        self.polled = []
        self.result_status = result_status
        self.result_output = "successful result; output is not attempt metadata"

    def start(self, request):
        self.started.append(request)
        if request.prepared_credentials is not None:
            request.prepared_credentials.close()
        return HarnessExecution(
            execution_id=request.execution_id or "integration-execution",
            harness_id=self.identifier,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
            native_session_id="integration-session",
            metadata={
                "process_id": "4242",
                "manifest_path": "C:/integration/manifest.json",
                "event_log_path": "C:/integration/events.jsonl",
            },
        )

    def get_result(self, execution_id):
        self.polled.append(execution_id)
        return HarnessExecutionResult(
            execution_id=execution_id,
            status=self.result_status,
            output=self.result_output,
        )

    def cancel(self, execution_id):
        return True


class MemoryRegistry:
    def __init__(self, adapter):
        self.adapter = adapter

    def get_adapter(self, harness_id):
        return self.adapter if harness_id == self.adapter.identifier else None


class MemoryWorkerCoordinator:
    def __init__(self):
        self.released = []

    def release(self, lease):
        self.released.append(lease)
        return True


def test_execution_coordinator_redacts_managed_credentials_before_result_persistence():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    execution_id = "redaction-boundary-execution"
    secret = "credential-output-secret-123456"
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id)
    attempt = ExecutionAttempt(
        task_id=task_id, id=attempt_id, status=AttemptStatus.QUEUED,
        role_id="implementation", harness_id="codex", model_id="test-model",
        metadata={"plan_version": 1},
    )
    repository = MemoryRepository(task, attempt)
    adapter = MemoryAdapter()
    adapter.supports_managed_credentials = True
    adapter.supports_output_redaction = True
    adapter.result_output = f"result contains {secret} and is otherwise safe"
    capabilities = HarnessCredentialCapabilities(
        harness_id="codex",
        supported_methods=frozenset({"environment"}),
        environment_allowlist=frozenset({"FRANK_TEST_TOKEN"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    lease = CredentialLease(
        execution_id=execution_id,
        harness_id="codex",
        credentials={"token": CredentialValue(secret)},
        allowed_credential_ids=frozenset({"token"}),
    )
    delivery = prepare_credential_delivery(
        lease=lease, capabilities=capabilities, method="environment",
        credential_ids=("token",),
        environment_bindings={"token": "FRANK_TEST_TOKEN"},
    )
    request = HarnessExecutionRequest(
        task_id=task_id, attempt_id=attempt_id, role_id="implementation",
        prompt="Run the test", execution_id=execution_id,
        prepared_credentials=delivery,
    )
    coordinator = HarnessExecutionCoordinator(
        repository=repository, registry=MemoryRegistry(adapter),
    )

    coordinator.start(request)
    result = coordinator.poll(task_id, attempt_id)

    assert secret not in result.output
    assert "[REDACTED]" in result.output
    assert repository.results[attempt_id].output == result.output
    assert secret not in repository.results[attempt_id].output
    assert execution_id not in coordinator._output_redactors


def test_output_redaction_failure_permanently_blocks_result_persistence():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    execution_id = "redaction-failure-execution"
    secret = "credential-output-secret-123456"
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id)
    attempt = ExecutionAttempt(
        task_id=task_id, id=attempt_id, status=AttemptStatus.QUEUED,
        role_id="implementation", harness_id="codex", model_id="test-model",
        metadata={"plan_version": 1},
    )
    repository = MemoryRepository(task, attempt)
    adapter = MemoryAdapter()
    adapter.supports_managed_credentials = True
    adapter.supports_output_redaction = True
    adapter.result_output = "x" * 8_000_001
    capabilities = HarnessCredentialCapabilities(
        harness_id="codex",
        supported_methods=frozenset({"environment"}),
        environment_allowlist=frozenset({"FRANK_TEST_TOKEN"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    lease = CredentialLease(
        execution_id=execution_id, harness_id="codex",
        credentials={"token": CredentialValue(secret)},
        allowed_credential_ids=frozenset({"token"}),
    )
    delivery = prepare_credential_delivery(
        lease=lease, capabilities=capabilities, method="environment",
        credential_ids=("token",),
        environment_bindings={"token": "FRANK_TEST_TOKEN"},
    )
    request = HarnessExecutionRequest(
        task_id=task_id, attempt_id=attempt_id, role_id="implementation",
        prompt="Run the test", execution_id=execution_id,
        prepared_credentials=delivery,
    )
    coordinator = HarnessExecutionCoordinator(
        repository=repository, registry=MemoryRegistry(adapter),
    )
    coordinator.start(request)

    result = coordinator.poll(task_id, attempt_id)
    assert result.status == "succeeded"
    assert result.output == ""

    # A fresh coordinator honors the durable failure marker and still
    # reconciles terminal state without exposing or persisting raw output.
    recovered_coordinator = HarnessExecutionCoordinator(
        repository=repository, registry=MemoryRegistry(adapter),
    )
    recovered = recovered_coordinator.poll(task_id, attempt_id)

    assert recovered.status == "succeeded"
    assert recovered.output == ""
    assert repository.attempt.status == AttemptStatus.SUCCEEDED
    assert repository.attempt.metadata["output_redaction_state"] == "failed"
    assert attempt_id not in repository.results
    assert secret not in repr(repository.results)


def test_worker_service_executes_prepared_attempt_through_terminal_persistence():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    now = datetime.now(timezone.utc)
    task = SimpleNamespace(
        id=task_id,
        current_attempt_id=attempt_id,
    )
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.QUEUED,
        role_id="implementation",
        harness_id="codex",
        model_id="test-model",
        metadata={"plan_version": 1},
    )
    repository = MemoryRepository(task, attempt)
    lease = WorkerLease(
        task_id=__import__("uuid").UUID(task_id),
        worker_id="integration-worker",
        token=uuid4(),
        leased_at=now,
        heartbeat_at=now,
        expires_at=now + timedelta(seconds=60),
    )
    orchestration = MemoryOrchestration(lease)
    adapter = MemoryAdapter()
    executions = HarnessExecutionCoordinator(
        repository=repository,
        registry=MemoryRegistry(adapter),
    )
    worker = HarnessWorker(
        orchestration=orchestration,
        repository=repository,
        worker_coordinator=MemoryWorkerCoordinator(),
        execution_coordinator=executions,
        request_factory=lambda current_task, current_attempt: HarnessExecutionRequest(
            task_id=str(current_task.id),
            attempt_id=str(current_attempt.id),
            role_id=current_attempt.role_id,
            prompt="Run the prepared integration task.",
            metadata={"harness_id": current_attempt.harness_id},
        ),
        worker_id="integration-worker",
        lease_seconds=60,
    )
    service = WorkerService(worker, max_active_executions=1)
    service.start()

    dispatched = service.run_once()
    assert dispatched["dispatched"] == 1
    assert dispatched["active_execution_count"] == 1
    assert repository.attempt.status == AttemptStatus.RUNNING
    assert repository.attempt.metadata["dispatch_state"] == "started"
    assert repository.attempt.metadata["harness_execution_id"] == "integration-execution"
    assert repository.attempt.metadata["execution_recovery_capabilities"] == [
        "live_process_reattachment",
        "terminal_state_reconciliation",
    ]
    assert len(adapter.started) == 1

    completed = service.run_once()
    assert completed["completed"] == 1
    assert completed["active_execution_count"] == 0
    assert repository.attempt.status == AttemptStatus.SUCCEEDED
    assert repository.attempt.finished_at is not None
    assert "successful result" not in repr(repository.attempt.metadata)
    assert repository.results[attempt_id].output == "successful result; output is not attempt metadata"
    assert adapter.polled == ["integration-execution"]
    assert orchestration.finalized == [
        (task_id, attempt_id, "integration-worker")
    ]

    service.request_shutdown()
    stopped = service.run_once()
    assert stopped["state"] == "stopped"
    assert stopped["can_exit"] is True



def _make_integration_lease(task_id, worker_id="integration-worker"):
    now = datetime.now(timezone.utc)
    return WorkerLease(
        task_id=__import__("uuid").UUID(task_id),
        worker_id=worker_id,
        token=uuid4(),
        leased_at=now,
        heartbeat_at=now,
        expires_at=now + timedelta(seconds=60),
    )


def _make_worker(repository, orchestration, adapter, worker_coordinator=None):
    executions = HarnessExecutionCoordinator(
        repository=repository,
        registry=MemoryRegistry(adapter),
    )
    worker = HarnessWorker(
        orchestration=orchestration,
        repository=repository,
        worker_coordinator=worker_coordinator or MemoryWorkerCoordinator(),
        execution_coordinator=executions,
        request_factory=lambda current_task, current_attempt: HarnessExecutionRequest(
            task_id=str(current_task.id),
            attempt_id=str(current_attempt.id),
            role_id=current_attempt.role_id,
            prompt="Run the prepared integration task.",
            metadata={"harness_id": current_attempt.harness_id},
        ),
        worker_id="integration-worker",
        lease_seconds=60,
    )
    return worker, executions


def test_restarted_worker_reattaches_to_persisted_execution_without_redispatch():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id)
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.QUEUED,
        role_id="implementation",
        harness_id="codex",
        model_id="test-model",
        metadata={"plan_version": 1},
    )
    repository = MemoryRepository(task, attempt)
    adapter = MemoryAdapter(result_status="running")
    first_orchestration = MemoryOrchestration(_make_integration_lease(task_id))
    first_worker, _ = _make_worker(repository, first_orchestration, adapter)

    dispatched = first_worker.claim_and_dispatch()
    assert dispatched is not None
    assert repository.attempt.status == AttemptStatus.RUNNING
    assert repository.attempt.metadata["native_process_id"] == "4242"
    assert repository.attempt.metadata["native_manifest_path"] == (
        "C:/integration/manifest.json"
    )

    recovery_orchestration = MemoryOrchestration(
        recoverable_lease=_make_integration_lease(task_id)
    )
    restarted_worker, _ = _make_worker(
        repository, recovery_orchestration, adapter
    )

    recovered = restarted_worker.recover_next_execution()

    assert recovered is not None
    assert recovered.execution_id == "integration-execution"
    assert recovered.execution.native_session_id == "integration-session"
    assert recovered.execution.metadata["recovered"] == "true"
    assert len(adapter.started) == 1
    assert adapter.polled == ["integration-execution"]
    assert repository.attempt.status == AttemptStatus.RUNNING


def test_cancel_control_waits_for_native_terminal_state_before_acknowledgement():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id)
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.QUEUED,
        role_id="implementation",
        harness_id="codex",
        model_id="test-model",
    )
    repository = MemoryRepository(task, attempt)
    lease = _make_integration_lease(task_id)
    orchestration = MemoryOrchestration(
        lease,
        pending_control=SimpleNamespace(action="cancel"),
    )
    adapter = MemoryAdapter(result_status="cancelled")
    worker_coordinator = MemoryWorkerCoordinator()
    worker, _ = _make_worker(
        repository, orchestration, adapter, worker_coordinator
    )

    session = worker.claim_and_dispatch()
    assert session is not None

    latest, outcome = worker.checkpoint(session)

    assert outcome["action"] == "cancel"
    assert outcome["acknowledged"] is True
    assert outcome["execution_status"] == "cancelled"
    assert repository.attempt.status == AttemptStatus.CANCELLED
    assert adapter.polled == ["integration-execution"]
    assert orchestration.controls_applied == [latest.lease]
    assert worker_coordinator.released == []
    assert worker.shutdown_snapshot()["active_session_count"] == 0


def test_unverified_credential_delivery_fails_closed_before_native_dispatch():
    from core.credentials.delivery import HarnessCredentialCapabilities
    from core.credentials.leases import CredentialLease
    from core.credentials.preparation import prepare_credential_delivery
    from core.credentials.providers import CredentialValue
    from integrations.worker import HarnessWorkerError

    secret = "integration-secret-must-not-reach-harness"
    credential_lease = CredentialLease(
        execution_id="integration-credential-execution",
        harness_id="codex",
        credentials={"token": CredentialValue(secret)},
        allowed_credential_ids=frozenset({"token"}),
    )
    capabilities = HarnessCredentialCapabilities(
        harness_id="codex",
        supported_methods=frozenset({"environment"}),
        environment_allowlist=frozenset({"INTEGRATION_TOKEN"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    delivery = prepare_credential_delivery(
        lease=credential_lease,
        capabilities=capabilities,
        method="environment",
        credential_ids=("token",),
        environment_bindings={"token": "INTEGRATION_TOKEN"},
    )

    task_id = str(uuid4())
    attempt_id = str(uuid4())
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id)
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.QUEUED,
        role_id="implementation",
        harness_id="codex",
        model_id="test-model",
    )
    repository = MemoryRepository(task, attempt)
    orchestration = MemoryOrchestration(
        _make_integration_lease(task_id), repository=repository
    )
    adapter = MemoryAdapter()
    executions = HarnessExecutionCoordinator(
        repository=repository,
        registry=MemoryRegistry(adapter),
    )
    worker = HarnessWorker(
        orchestration=orchestration,
        repository=repository,
        worker_coordinator=MemoryWorkerCoordinator(),
        execution_coordinator=executions,
        request_factory=lambda current_task, current_attempt: HarnessExecutionRequest(
            task_id=str(current_task.id),
            attempt_id=str(current_attempt.id),
            role_id=current_attempt.role_id,
            prompt="Run without exposing credentials.",
            metadata={"harness_id": current_attempt.harness_id},
            execution_id="integration-credential-execution",
            prepared_credentials=delivery,
        ),
        worker_id="integration-worker",
        lease_seconds=60,
    )

    with pytest.raises(HarnessWorkerError, match="failed before native dispatch"):
        worker.claim_and_dispatch()

    assert credential_lease.closed
    assert adapter.started == []
    assert orchestration.pre_dispatch_failures
    assert repository.attempt.status == AttemptStatus.FAILED
    assert repository.attempt.failure_category == "pre_dispatch_failure"
    assert repository.attempt.started_at is not None
    assert repository.task.status == TaskStatus.FAILED
    assert secret not in repr(repository.attempt.metadata)



def test_recovery_capabilities_are_explicit_and_closed_by_default():
    adapter = SimpleNamespace(identifier="hermes")
    task_id = str(uuid4())
    attempt = ExecutionAttempt(
        task_id=task_id,
        status=AttemptStatus.RUNNING,
        harness_id="hermes",
        metadata={"dispatch_state": "started"},
    )
    repository = MemoryRepository(
        SimpleNamespace(id=task_id, current_attempt_id=attempt.id),
        attempt,
    )
    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=MemoryRegistry(adapter),
    )

    assert coordinator.recovery_capabilities("hermes") == frozenset()


def test_unsupported_harness_recovery_requires_reconciliation_without_redispatch():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    started_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": "hermes-existing-execution",
        "native_process_id": "4242",
        "native_manifest_path": "C:/integration/hermes-manifest.json",
        "native_session_id": "hermes-session",
    }
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id, status=TaskStatus.EXECUTING)
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.RUNNING,
        role_id="implementation",
        harness_id="hermes",
        model_id="test-model",
        started_at=started_at,
        metadata=metadata,
    )
    repository = MemoryRepository(task, attempt)
    adapter = MemoryAdapter(
        identifier="hermes",
        result_status="running",
        recovery_capabilities=(),
    )
    orchestration = MemoryOrchestration(
        recoverable_lease=_make_integration_lease(task_id)
    )
    worker_coordinator = MemoryWorkerCoordinator()
    worker, _ = _make_worker(
        repository, orchestration, adapter, worker_coordinator
    )

    with pytest.raises(
        HarnessWorkerError,
        match="does not declare live process reattachment",
    ):
        worker.recover_next_execution()

    assert adapter.started == []
    assert adapter.polled == []
    assert repository.attempt.status == AttemptStatus.RUNNING
    assert repository.attempt.metadata == metadata
    assert worker_coordinator.released == []



def test_execution_coordinator_acknowledges_only_persisted_terminal_attempt():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    execution_id = "provider-terminal-execution"
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id, status=TaskStatus.COMPLETED)
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.SUCCEEDED,
        role_id="implementation",
        harness_id="hermes",
        model_id="test-model",
        started_at=datetime.now(timezone.utc),
        finished_at=datetime.now(timezone.utc),
        metadata={"harness_execution_id": execution_id},
    )
    repository = MemoryRepository(task, attempt)

    class AcknowledgingAdapter(MemoryAdapter):
        identifier = "hermes"

        def __init__(self):
            super().__init__(identifier="hermes")
            self.acknowledged = []

        def acknowledge_terminal(self, value):
            self.acknowledged.append(value)

    adapter = AcknowledgingAdapter()
    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=MemoryRegistry(adapter),
    )

    assert coordinator.acknowledge_completion(task_id, attempt_id) is True
    assert adapter.acknowledged == [execution_id]


def test_execution_coordinator_rejects_acknowledgement_before_terminal_attempt():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id)
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.RUNNING,
        role_id="implementation",
        harness_id="hermes",
        model_id="test-model",
        metadata={"harness_execution_id": "provider-running-execution"},
    )
    repository = MemoryRepository(task, attempt)
    adapter = MemoryAdapter(identifier="hermes")
    adapter.acknowledge_terminal = lambda _execution_id: None
    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=MemoryRegistry(adapter),
    )

    with pytest.raises(Exception, match="persisted terminal attempt"):
        coordinator.acknowledge_completion(task_id, attempt_id)



def test_execution_coordinator_rejects_ack_when_task_finalization_has_not_committed():
    task_id = str(uuid4())
    attempt_id = str(uuid4())
    task = SimpleNamespace(
        id=task_id, current_attempt_id=attempt_id, status=TaskStatus.EXECUTING,
    )
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.SUCCEEDED,
        role_id="implementation",
        harness_id="hermes",
        model_id="test-model",
        started_at=datetime.now(timezone.utc),
        finished_at=datetime.now(timezone.utc),
        metadata={"harness_execution_id": "provider-terminal-execution"},
    )
    repository = MemoryRepository(task, attempt)

    class AcknowledgingAdapter(MemoryAdapter):
        identifier = "hermes"

        def acknowledge_terminal(self, _execution_id):
            raise AssertionError("task finalization must be checked before remote ack")

    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=MemoryRegistry(AcknowledgingAdapter(identifier="hermes")),
    )

    with pytest.raises(Exception, match="matching task to be finalized"):
        coordinator.acknowledge_completion(task_id, attempt_id)


def test_execution_coordinator_restores_only_matching_persisted_running_execution():
    task_id, attempt_id = str(uuid4()), str(uuid4())
    execution_id = "provider-reconnect-execution"
    task = SimpleNamespace(id=task_id, current_attempt_id=attempt_id)
    attempt = ExecutionAttempt(
        task_id=task_id, id=attempt_id, status=AttemptStatus.RUNNING,
        role_id="implementation", harness_id="hermes", model_id="test-model",
        started_at=datetime.now(timezone.utc),
        metadata={
            "dispatch_state": "started",
            "harness_execution_id": execution_id,
        },
    )
    repository = MemoryRepository(task, attempt)

    class RestoringAdapter(MemoryAdapter):
        def __init__(self):
            super().__init__(identifier="hermes")
            self.restored = []

        def restore_existing(self, request):
            self.restored.append(request)
            return HarnessExecution(
                execution_id=execution_id, harness_id="hermes",
                task_id=task_id, attempt_id=attempt_id, status="running",
            )

    adapter = RestoringAdapter()
    coordinator = HarnessExecutionCoordinator(
        repository=repository, registry=MemoryRegistry(adapter),
    )
    request = HarnessExecutionRequest(
        task_id=task_id, attempt_id=attempt_id, role_id="implementation",
        prompt="resume", metadata={"harness_id": "hermes"},
    )

    restored = coordinator.restore_existing(request)

    assert restored.execution_id == execution_id
    assert adapter.restored[0].execution_id == execution_id
    assert adapter.started == []


def test_execution_coordinator_rejects_restore_for_nonrunning_attempt():
    task_id, attempt_id = str(uuid4()), str(uuid4())
    attempt = ExecutionAttempt(
        task_id=task_id, id=attempt_id, status=AttemptStatus.QUEUED,
        role_id="implementation", harness_id="hermes",
        metadata={"dispatch_state": "started", "harness_execution_id": "queued-execution"},
    )
    repository = MemoryRepository(
        SimpleNamespace(id=task_id, current_attempt_id=attempt_id), attempt,
    )
    adapter = MemoryAdapter(identifier="hermes")
    coordinator = HarnessExecutionCoordinator(
        repository=repository, registry=MemoryRegistry(adapter),
    )
    request = HarnessExecutionRequest(
        task_id=task_id, attempt_id=attempt_id, role_id="implementation",
        prompt="resume", metadata={"harness_id": "hermes"},
    )

    with pytest.raises(Exception, match="not eligible for live restoration"):
        coordinator.restore_existing(request)
    assert adapter.started == []


def test_execution_coordinator_uses_generic_completion_store_contract():
    task_id, attempt_id = str(uuid4()), str(uuid4())
    execution_id = "provider-completion-store-execution"
    task = SimpleNamespace(
        id=task_id, current_attempt_id=attempt_id, status=TaskStatus.COMPLETED,
    )
    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.SUCCEEDED,
        role_id="implementation",
        harness_id="hermes",
        model_id="test-model",
        started_at=datetime.now(timezone.utc),
        finished_at=datetime.now(timezone.utc),
        metadata={"harness_execution_id": execution_id},
    )
    repository = MemoryRepository(task, attempt)

    class AcknowledgingAdapter(MemoryAdapter):
        identifier = "hermes"

        def __init__(self):
            super().__init__(identifier="hermes")
            self.acknowledged = []

        def acknowledge_terminal(self, value):
            self.acknowledged.append(value)

    class CompletionStore:
        def __init__(self):
            self.intents = []
            self.marked = []

        def persist_intent(self, current_task_id, current_attempt_id):
            self.intents.append((current_task_id, current_attempt_id))
            return True

        def has_terminal_ack(self, **_kwargs):
            return False

        def mark_acknowledged(self, current_execution_id):
            self.marked.append(current_execution_id)
            return True

    adapter = AcknowledgingAdapter()
    store = CompletionStore()
    registry = MemoryRegistry(adapter)
    registry.completion_store = store
    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=registry,
    )

    assert coordinator.persist_completion_ack_intent(task_id, attempt_id) is True
    assert coordinator.acknowledge_completion(task_id, attempt_id) is True
    assert store.intents == [(task_id, attempt_id)]
    assert adapter.acknowledged == [execution_id]
    assert store.marked == [execution_id]
