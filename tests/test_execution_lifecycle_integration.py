from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from core.orchestrator.models import AttemptStatus, ExecutionAttempt
from core.orchestrator.workers import WorkerLease
from integrations.contracts import (
    HarnessExecution,
    HarnessExecutionRequest,
    HarnessExecutionResult,
)
from integrations.execution import HarnessExecutionCoordinator
from integrations.worker import HarnessWorker
from integrations.worker_service import WorkerService


class MemoryRepository:
    def __init__(self, task, attempt):
        self.task = task
        self.attempt = attempt
        self.update_events = []

    def get_task(self, task_id):
        return self.task if str(self.task.id) == str(task_id) else None

    def get_attempts(self, task_id):
        return [self.attempt] if str(self.attempt.task_id) == str(task_id) else []

    def update_attempt(self, attempt, *, expected_status, actor):
        assert self.attempt.status == expected_status
        self.update_events.append((expected_status, attempt.status, actor))
        self.attempt = attempt


class MemoryOrchestration:
    def __init__(self, lease):
        self.lease = lease
        self.finalized = []

    def claim_recoverable_task(self, *, worker_id, lease_seconds):
        return None

    def claim_next_task(self, *, worker_id, lease_seconds):
        if self.lease is None:
            return None
        lease = self.lease
        self.lease = None
        return lease

    def heartbeat(self, lease, *, lease_seconds):
        return lease

    def get_pending_worker_control(self, lease):
        return None

    def finalize_execution(self, lease, attempt_id, *, actor):
        self.finalized.append((str(lease.task_id), attempt_id, actor))
        return True


class MemoryAdapter:
    identifier = "codex"
    supports_managed_credentials = False

    def __init__(self):
        self.started = []
        self.polled = []

    def start(self, request):
        self.started.append(request)
        return HarnessExecution(
            execution_id=request.execution_id or "integration-execution",
            harness_id=self.identifier,
            task_id=request.task_id,
            attempt_id=request.attempt_id,
            status="running",
        )

    def get_result(self, execution_id):
        self.polled.append(execution_id)
        return HarnessExecutionResult(
            execution_id=execution_id,
            status="succeeded",
            output="successful result; output is not attempt metadata",
        )

    def cancel(self, execution_id):
        return True


class MemoryRegistry:
    def __init__(self, adapter):
        self.adapter = adapter

    def get_adapter(self, harness_id):
        return self.adapter if harness_id == self.adapter.identifier else None


class MemoryWorkerCoordinator:
    def release(self, lease):
        return True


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
    assert len(adapter.started) == 1

    completed = service.run_once()
    assert completed["completed"] == 1
    assert completed["active_execution_count"] == 0
    assert repository.attempt.status == AttemptStatus.SUCCEEDED
    assert repository.attempt.finished_at is not None
    assert "successful result" not in repr(repository.attempt.metadata)
    assert adapter.polled == ["integration-execution"]
    assert orchestration.finalized == [
        (task_id, attempt_id, "integration-worker")
    ]

    service.request_shutdown()
    stopped = service.run_once()
    assert stopped["state"] == "stopped"
    assert stopped["can_exit"] is True
