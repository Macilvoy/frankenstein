from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from core.orchestrator.models import AttemptStatus
from integrations.execution import HarnessExecutionRequest
from integrations.worker import (
    HarnessWorker,
    HarnessWorkerError,
    HarnessWorkerSession,
)


TASK_ID = "m275-task"
ATTEMPT_ID = "m275-attempt"
WORKER_ID = "m275-worker"


def make_lease():
    now = datetime.now(timezone.utc)
    return SimpleNamespace(
        task_id=TASK_ID,
        worker_id=WORKER_ID,
        token="synthetic-lease-token",
        leased_at=now,
        heartbeat_at=now,
        expires_at=now + timedelta(seconds=60),
    )


def make_request():
    # claim_and_dispatch only requires the request type and matching IDs.
    # Constructing it without invoking its application-specific initializer
    # keeps this test independent of unrelated request defaults.
    request = object.__new__(HarnessExecutionRequest)
    object.__setattr__(request, "task_id", TASK_ID)
    object.__setattr__(request, "attempt_id", ATTEMPT_ID)
    return request


class FakeRepository:
    def __init__(self, *, status=AttemptStatus.QUEUED, metadata=None):
        self.task = SimpleNamespace(
            id=TASK_ID,
            current_attempt_id=ATTEMPT_ID,
        )
        self.attempt = SimpleNamespace(
            id=ATTEMPT_ID,
            status=status,
            metadata=dict(metadata or {}),
        )
        self.update_calls = []
        self.fail_update = False

    def get_task(self, task_id):
        assert str(task_id) == TASK_ID
        return self.task

    def get_attempts(self, task_id):
        assert str(task_id) == TASK_ID
        return [self.attempt]

    def update_attempt(self, attempt, *, expected_status, actor):
        self.update_calls.append((attempt, expected_status, actor))
        if self.fail_update:
            raise RuntimeError("synthetic persistence failure")
        self.attempt = attempt


class FakeOrchestration:
    def __init__(self, lease=None):
        self.lease = lease or make_lease()
        self.claim_calls = []
        self.heartbeat_calls = []
        self.finalize_calls = []
        self.pre_dispatch_failure_calls = []
        self.pending = None
        self.acknowledged_status = "paused"
        self.fail_heartbeat = False
        self.fail_finalize = False
        self.fail_acknowledgement = False
        self.events = []

    def claim_next_task(self, **kwargs):
        self.claim_calls.append(kwargs)
        return self.lease

    def heartbeat(self, lease, *, lease_seconds):
        self.heartbeat_calls.append((lease, lease_seconds))
        if self.fail_heartbeat:
            raise RuntimeError("synthetic heartbeat failure")
        renewed = SimpleNamespace(
            task_id=lease.task_id,
            worker_id=lease.worker_id,
            token=lease.token,
            leased_at=lease.leased_at,
            heartbeat_at=datetime.now(timezone.utc),
            expires_at=datetime.now(timezone.utc)
            + timedelta(seconds=lease_seconds),
        )
        self.lease = renewed
        return renewed

    def get_pending_worker_control(self, lease):
        return self.pending

    def apply_worker_control(self, lease):
        self.events.append("task-control-finalized")
        if self.fail_acknowledgement:
            raise RuntimeError("synthetic acknowledgement failure")
        return self.acknowledged_status

    def finalize_execution(self, lease, attempt_id, *, actor):
        self.events.append("task-finalized")
        self.finalize_calls.append((lease, attempt_id, actor))
        if self.fail_finalize:
            raise RuntimeError("synthetic finalization failure")
        return "completed"

    def fail_pre_dispatch_execution(
        self, lease, attempt_id, *, failure_type, actor
    ):
        self.pre_dispatch_failure_calls.append(
            (lease, attempt_id, failure_type, actor)
        )


class FakeWorkerCoordinator:
    def __init__(self, result=True):
        self.result = result
        self.release_calls = []

    def release(self, lease):
        self.release_calls.append(lease)
        return self.result


class FakeExecutions:
    def __init__(self, *, result=None, start_error=None, poll_error=None):
        self.result = result or SimpleNamespace(status="running")
        self.start_error = start_error
        self.poll_error = poll_error
        self.start_calls = []
        self.poll_calls = []
        self.cancel_calls = []
        self.acknowledge_calls = []
        self.events = []
        self.fail_acknowledge = False

    def start(self, request, *, actor):
        self.start_calls.append((request, actor))
        if self.start_error:
            raise self.start_error
        return SimpleNamespace(
            execution_id="synthetic-execution",
            harness_id="synthetic",
            status="running",
        )

    def poll(self, task_id, attempt_id, *, actor):
        self.poll_calls.append((task_id, attempt_id, actor))
        if self.poll_error:
            raise self.poll_error
        return self.result

    def acknowledge_terminal(self, task_id, attempt_id):
        if self.fail_acknowledge:
            raise RuntimeError("synthetic supervisor acknowledgement failure")
        self.acknowledge_calls.append((task_id, attempt_id))
        self.events.append("supervisor-acknowledged")

    def cancel(self, task_id, attempt_id):
        self.cancel_calls.append((task_id, attempt_id))
        return "cancel-requested"


def make_worker(
    *,
    attempt_status=AttemptStatus.QUEUED,
    metadata=None,
    result=None,
    start_error=None,
    poll_error=None,
    release_result=True,
):
    lease = make_lease()
    repository = FakeRepository(
        status=attempt_status,
        metadata=metadata,
    )
    orchestration = FakeOrchestration(lease)
    worker_coordinator = FakeWorkerCoordinator(release_result)
    executions = FakeExecutions(
        result=result,
        start_error=start_error,
        poll_error=poll_error,
    )
    executions.events = orchestration.events

    # Bypass application wiring. These tests exercise the worker's public
    # lifecycle methods against deterministic, isolated collaborators.
    worker = object.__new__(HarnessWorker)
    worker._orchestration = orchestration
    worker._repository = repository
    worker._workers = worker_coordinator
    worker._executions = executions
    worker._worker_id = WORKER_ID
    worker._lease_seconds = 60
    worker._request_factory = lambda task, attempt: make_request()
    worker._accepting_work = True
    worker._terminal_ack_pending = set()

    # Session registry mechanics are outside this lifecycle test batch.
    worker._validate_session = lambda session: None
    worker._remember_session = lambda session: session
    worker._forget_session = lambda session: None

    return (
        worker,
        repository,
        orchestration,
        worker_coordinator,
        executions,
        lease,
    )


def make_session(lease, *, execution=None):
    return HarnessWorkerSession(
        lease=lease,
        task_id=TASK_ID,
        attempt_id=ATTEMPT_ID,
        execution=execution or SimpleNamespace(status="running"),
    )


def test_claim_and_dispatch_uses_persisted_attempt_and_claimed_lease():
    worker, repo, orchestration, workers, executions, lease = make_worker()

    session = worker.claim_and_dispatch()

    assert session is not None
    assert session.lease is lease
    assert session.task_id == TASK_ID
    assert session.attempt_id == ATTEMPT_ID
    assert len(orchestration.claim_calls) == 1
    assert orchestration.claim_calls[0]["worker_id"] == WORKER_ID
    assert len(executions.start_calls) == 1
    assert executions.start_calls[0][0].task_id == TASK_ID
    assert executions.start_calls[0][0].attempt_id == ATTEMPT_ID
    assert repo.update_calls == []
    assert workers.release_calls == []


def test_claim_and_dispatch_does_not_create_a_new_attempt():
    worker, repo, orchestration, _, executions, _ = make_worker()

    session = worker.claim_and_dispatch()

    assert session.attempt_id == ATTEMPT_ID
    assert repo.attempt.id == ATTEMPT_ID
    assert repo.update_calls == []
    assert len(executions.start_calls) == 1


def test_definite_pre_dispatch_failure_is_finalized_atomically():
    worker, repo, orchestration, workers, executions, lease = make_worker()
    worker._request_factory = lambda task, attempt: (
        (_ for _ in ()).throw(ValueError("request preparation failed"))
    )

    with pytest.raises(HarnessWorkerError, match="before native dispatch"):
        worker.claim_and_dispatch()

    assert executions.start_calls == []
    assert len(orchestration.pre_dispatch_failure_calls) == 1
    call = orchestration.pre_dispatch_failure_calls[0]
    assert call[0] is lease
    assert call[1] == ATTEMPT_ID
    assert call[2] == "ValueError"
    assert workers.release_calls == []


def test_ambiguous_dispatch_failure_retains_lease_and_evidence():
    worker, repo, orchestration, workers, executions, lease = make_worker(
        metadata={"dispatch_state": "started"},
        start_error=RuntimeError("transport failed after dispatch intent"),
    )

    with pytest.raises(HarnessWorkerError, match="lease is retained"):
        worker.claim_and_dispatch()

    assert len(executions.start_calls) == 1
    assert orchestration.pre_dispatch_failure_calls == []
    assert workers.release_calls == []
    assert repo.attempt.metadata["dispatch_state"] == "started"


def test_pre_dispatch_finalization_persistence_failure_retains_lease():
    worker, repo, orchestration, workers, executions, lease = make_worker()
    orchestration.fail_pre_dispatch_execution = (
        lambda *args, **kwargs: (_ for _ in ()).throw(
            RuntimeError("synthetic DB failure")
        )
    )
    worker._request_factory = lambda task, attempt: (
        (_ for _ in ()).throw(ValueError("preparation failure"))
    )

    with pytest.raises(HarnessWorkerError, match="lease is retained"):
        worker.claim_and_dispatch()

    assert executions.start_calls == []
    assert workers.release_calls == []


def test_heartbeat_returns_new_session_with_renewed_lease():
    worker, _, orchestration, _, _, lease = make_worker()
    session = make_session(lease)

    renewed = worker.heartbeat(session)

    assert renewed is not session
    assert renewed.lease is orchestration.lease
    assert renewed.task_id == session.task_id
    assert renewed.attempt_id == session.attempt_id
    assert renewed.execution is session.execution
    assert len(orchestration.heartbeat_calls) == 1


def test_heartbeat_failure_does_not_release_or_cancel_execution():
    worker, _, orchestration, workers, executions, lease = make_worker()
    orchestration.fail_heartbeat = True

    with pytest.raises(HarnessWorkerError, match="lease renewal failed"):
        worker.heartbeat(make_session(lease))

    assert workers.release_calls == []
    assert executions.cancel_calls == []


def test_running_poll_renews_lease_without_finalization():
    worker, _, orchestration, _, executions, lease = make_worker(
        result=SimpleNamespace(status="running")
    )

    renewed, result = worker.poll(make_session(lease))

    assert result.status == "running"
    assert renewed.lease is orchestration.lease
    assert len(orchestration.heartbeat_calls) == 1
    assert len(executions.poll_calls) == 1
    assert orchestration.finalize_calls == []


@pytest.mark.parametrize(
    "status",
    ["succeeded", "failed", "cancelled", "interrupted"],
)
def test_terminal_poll_finalizes_execution(status):
    worker, _, orchestration, _, executions, lease = make_worker(
        result=SimpleNamespace(status=status)
    )

    renewed, result = worker.poll(make_session(lease))

    assert result.status == status
    assert renewed.lease is orchestration.lease
    assert len(orchestration.finalize_calls) == 1
    assert orchestration.finalize_calls[0][1] == ATTEMPT_ID
    assert orchestration.finalize_calls[0][2] == WORKER_ID
    assert executions.acknowledge_calls == [(TASK_ID, ATTEMPT_ID)]
    assert orchestration.events == ["task-finalized", "supervisor-acknowledged"]


def test_supervisor_acknowledgement_retries_after_task_lease_was_finalized():
    worker, _, orchestration, _, executions, lease = make_worker(
        result=SimpleNamespace(status="succeeded")
    )
    executions.fail_acknowledge = True

    with pytest.raises(HarnessWorkerError, match="acknowledgement failed"):
        worker.poll(make_session(lease))

    assert len(orchestration.finalize_calls) == 1
    assert (TASK_ID, ATTEMPT_ID) in worker._terminal_ack_pending
    assert executions.acknowledge_calls == []

    executions.fail_acknowledge = False
    renewed, result = worker.poll(make_session(lease))

    assert result.status == "succeeded"
    assert renewed.lease is lease
    assert len(orchestration.finalize_calls) == 1
    assert executions.acknowledge_calls == [(TASK_ID, ATTEMPT_ID)]
    assert worker._terminal_ack_pending == set()
    assert orchestration.events == ["task-finalized", "supervisor-acknowledged"]


def test_terminal_poll_acknowledges_pending_control_instead_of_finalizing():
    worker, _, orchestration, _, executions, lease = make_worker(
        result=SimpleNamespace(status="succeeded")
    )
    orchestration.pending = SimpleNamespace(action="pause")

    worker.poll(make_session(lease))

    assert orchestration.finalize_calls == []
    assert executions.acknowledge_calls == [(TASK_ID, ATTEMPT_ID)]
    assert orchestration.events == ["task-control-finalized", "supervisor-acknowledged"]


def test_terminal_poll_finalization_failure_does_not_release_lease():
    worker, _, orchestration, workers, executions, lease = make_worker(
        result=SimpleNamespace(status="succeeded")
    )
    orchestration.fail_finalize = True

    with pytest.raises(HarnessWorkerError, match="could not be finalized"):
        worker.poll(make_session(lease))

    assert len(orchestration.finalize_calls) == 1
    assert workers.release_calls == []
    assert executions.acknowledge_calls == []


def test_poll_sends_pending_cancel_to_native_harness():
    worker, _, orchestration, _, executions, lease = make_worker(
        result=SimpleNamespace(status="running")
    )
    orchestration.pending = SimpleNamespace(action="cancel")

    renewed, result = worker.poll(make_session(lease))

    assert result.status == "running"
    assert renewed.lease is orchestration.lease
    assert executions.cancel_calls == [(TASK_ID, ATTEMPT_ID)]
    assert orchestration.finalize_calls == []


def test_poll_does_not_cancel_for_pending_pause():
    worker, _, orchestration, _, executions, lease = make_worker(
        result=SimpleNamespace(status="running")
    )
    orchestration.pending = SimpleNamespace(action="pause")

    worker.poll(make_session(lease))

    assert executions.cancel_calls == []


def test_pause_checkpoint_waits_for_running_execution():
    worker, _, orchestration, workers, executions, lease = make_worker()
    orchestration.pending = SimpleNamespace(action="pause")

    renewed, outcome = worker.checkpoint(make_session(lease))

    assert outcome["action"] == "pause"
    assert outcome["acknowledged"] is False
    assert outcome["execution_status"] == "running"
    assert orchestration.lease is renewed.lease
    assert executions.cancel_calls == []
    assert workers.release_calls == []


def test_pause_checkpoint_acknowledges_only_after_terminal_execution():
    worker, _, orchestration, workers, executions, lease = make_worker(
        result=SimpleNamespace(status="succeeded")
    )
    orchestration.pending = SimpleNamespace(action="pause")

    _, outcome = worker.checkpoint(make_session(lease))

    assert outcome["action"] == "pause"
    assert outcome["acknowledged"] is True
    assert outcome["task_status"] == "paused"
    assert executions.cancel_calls == []
    assert workers.release_calls == []
    assert executions.acknowledge_calls == [(TASK_ID, ATTEMPT_ID)]
    assert orchestration.events == ["task-control-finalized", "supervisor-acknowledged"]


def test_cancel_checkpoint_requests_cancel_but_waits_for_terminal_state():
    worker, _, orchestration, workers, executions, lease = make_worker()
    orchestration.pending = SimpleNamespace(action="cancel")

    _, outcome = worker.checkpoint(make_session(lease))

    assert outcome["action"] == "cancel"
    assert outcome["acknowledged"] is False
    assert outcome["execution_status"] == "running"
    assert executions.cancel_calls == [(TASK_ID, ATTEMPT_ID)]
    assert workers.release_calls == []


def test_cancel_checkpoint_acknowledges_after_terminal_execution():
    worker, _, orchestration, workers, executions, lease = make_worker(
        result=SimpleNamespace(status="cancelled")
    )
    orchestration.pending = SimpleNamespace(action="cancel")

    _, outcome = worker.checkpoint(make_session(lease))

    assert outcome["acknowledged"] is True
    assert outcome["execution_status"] == "cancelled"
    assert executions.cancel_calls == [(TASK_ID, ATTEMPT_ID)]
    assert workers.release_calls == []
    assert executions.acknowledge_calls == [(TASK_ID, ATTEMPT_ID)]
    assert orchestration.events == ["task-control-finalized", "supervisor-acknowledged"]


def test_control_acknowledgement_failure_does_not_release_lease():
    worker, _, orchestration, workers, _, lease = make_worker(
        result=SimpleNamespace(status="succeeded")
    )
    orchestration.pending = SimpleNamespace(action="pause")
    orchestration.fail_acknowledgement = True

    with pytest.raises(HarnessWorkerError, match="acknowledgement failed"):
        worker.checkpoint(make_session(lease))

    assert workers.release_calls == []


def test_explicit_release_forwards_exact_lease():
    worker, _, _, workers, _, lease = make_worker()
    session = make_session(lease)

    assert worker.release(session) is True

    assert workers.release_calls == [lease]


def test_failed_explicit_release_does_not_report_success():
    worker, _, _, workers, _, lease = make_worker(release_result=False)

    assert worker.release(make_session(lease)) is False

    assert workers.release_calls == [lease]


def test_cancel_requests_native_cancel_without_releasing_lease():
    worker, _, _, workers, executions, lease = make_worker()

    result = worker.cancel(make_session(lease))

    assert result == "cancel-requested"
    assert executions.cancel_calls == [(TASK_ID, ATTEMPT_ID)]
    assert workers.release_calls == []


def test_integrated_claim_heartbeat_poll_and_terminal_finalization():
    worker, _, orchestration, workers, executions, _ = make_worker(
        result=SimpleNamespace(status="succeeded")
    )

    session = worker.claim_and_dispatch()
    assert session is not None

    renewed, result = worker.poll(session)

    assert result.status == "succeeded"
    assert len(orchestration.claim_calls) == 1
    assert len(executions.start_calls) == 1
    assert len(orchestration.heartbeat_calls) == 1
    assert len(executions.poll_calls) == 1
    assert len(orchestration.finalize_calls) == 1
    assert workers.release_calls == []
    assert renewed.lease is orchestration.lease
