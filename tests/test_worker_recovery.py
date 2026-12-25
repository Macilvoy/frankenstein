from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from pathlib import Path

import pytest

from core.orchestrator.models import AttemptStatus, ExecutionAttempt, TaskStatus
from integrations.contracts import ExecutionRecoveryCapability, HarnessExecution, HarnessExecutionRequest
from integrations.worker import HarnessWorker, HarnessWorkerError


TASK_ID = "task-recovery-test"
ATTEMPT_ID = "attempt-recovery-test"
EXECUTION_ID = "execution-recovery-test"
SESSION_ID = "codex-session-test"
NOW = datetime.now(timezone.utc)


def make_attempt(metadata=None):
    return ExecutionAttempt(
        task_id=TASK_ID,
        id=ATTEMPT_ID,
        status=AttemptStatus.RUNNING,
        harness_id="codex",
        started_at=NOW,
        metadata=dict(metadata or {
            "dispatch_state": "started",
            "harness_execution_id": EXECUTION_ID,
            "native_process_id": "12345",
            "native_manifest_path": "C:/fake/execution/manifest.json",
            "native_session_id": SESSION_ID,
        }),
    )


class FakeRepository:
    def __init__(self, attempt):
        self.task = SimpleNamespace(
            id=TASK_ID,
            current_attempt_id=ATTEMPT_ID,
        )
        self.attempt = attempt
        self.update_calls = []
        self.fail_update = False

    def get_task(self, task_id):
        assert task_id == TASK_ID
        return self.task

    def get_attempts(self, task_id):
        assert task_id == TASK_ID
        return [self.attempt]

    def update_attempt(self, attempt, *, expected_status, actor):
        self.update_calls.append((attempt, expected_status, actor))
        if self.fail_update:
            raise RuntimeError("simulated persistence failure")
        assert self.attempt.status == expected_status
        self.attempt = attempt


class FakeOrchestration:
    def __init__(self, lease):
        self.lease = lease
        self.claim_calls = []
        self.finalize_calls = []
        self.fail_finalize = False

    def claim_next_task(self, **kwargs):
        raise AssertionError("Recovery must not claim a new task.")

    def heartbeat(self, *args, **kwargs):
        raise AssertionError("Unexpected heartbeat.")

    def claim_recoverable_task(self, **kwargs):
        self.claim_calls.append(kwargs)
        return self.lease

    def finalize_execution(self, lease, attempt_id, *, actor):
        self.finalize_calls.append((lease, attempt_id, actor))
        if self.fail_finalize:
            raise RuntimeError("simulated finalization failure")


class FakeWorkerCoordinator:
    def __init__(self):
        self.release_calls = []

    def release(self, lease):
        self.release_calls.append(lease)


class FakeExecutionCoordinator:
    recovery_capabilities_set = frozenset({
        ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT,
        ExecutionRecoveryCapability.TERMINAL_STATE_RECONCILIATION,
    })

    def __init__(self, result=None, error=None):
        self.result = result or SimpleNamespace(status="running")
        self.error = error
        self.poll_calls = []
        self.start_calls = []
        self.cancel_calls = []

    def recovery_capabilities(self, harness_id):
        assert harness_id == "codex"
        return self.recovery_capabilities_set

    def start(self, *args, **kwargs):
        self.start_calls.append((args, kwargs))
        raise AssertionError("Recovery must never start or redispatch.")

    def poll(self, task_id, attempt_id, *, actor="worker"):
        self.poll_calls.append((task_id, attempt_id, actor))
        if self.error is not None:
            raise self.error
        return self.result

    def cancel(self, *args, **kwargs):
        self.cancel_calls.append((args, kwargs))


def make_worker(*, attempt=None, poll_error=None, result=None):
    attempt = attempt or make_attempt()
    repository = FakeRepository(attempt)

    lease = SimpleNamespace(
        task_id=TASK_ID,
        worker_id="recovery-test-worker",
        token="test-lease-token",
    )
    orchestration = FakeOrchestration(lease)
    worker_coordinator = FakeWorkerCoordinator()
    executions = FakeExecutionCoordinator(
        result=result,
        error=poll_error,
    )

    worker = HarnessWorker(
        orchestration=orchestration,
        repository=repository,
        worker_coordinator=worker_coordinator,
        execution_coordinator=executions,
        request_factory=lambda task, current_attempt: (
            pytest.fail("Recovery must not prepare or dispatch a new request.")
        ),
        worker_id="recovery-test-worker",
        lease_seconds=60,
    )

    return (
        worker,
        repository,
        orchestration,
        worker_coordinator,
        executions,
        lease,
    )


def make_terminal_attempt(status="succeeded", **metadata_overrides):
    attempt = make_attempt()
    metadata = dict(attempt.metadata)
    metadata.update({
        "last_reconciled_at": NOW.isoformat(),
        "last_native_status": status,
        "native_exit_confirmed": False,
        "recovery_blocked": True,
    })
    metadata.update(metadata_overrides)
    return replace(
        attempt,
        status=AttemptStatus(status),
        metadata=metadata,
    )


@pytest.mark.parametrize(
    "status",
    ("succeeded", "failed", "cancelled", "interrupted"),
)
def test_terminal_recovery_finalizes_reconciled_execution(status):
    attempt = make_terminal_attempt(status)
    (
        worker,
        repository,
        orchestration,
        coordinator,
        executions,
        lease,
    ) = make_worker(attempt=attempt)

    assert worker.recover_next_execution() is None

    assert orchestration.finalize_calls == [
        (lease, ATTEMPT_ID, "recovery:recovery-test-worker")
    ]
    assert executions.poll_calls == []
    assert executions.start_calls == []
    assert coordinator.release_calls == []
    assert repository.update_calls == []
    assert repository.attempt.metadata["last_reconciled_at"]
    assert repository.attempt.metadata["native_exit_confirmed"] is False
    assert repository.attempt.metadata["recovery_blocked"] is True
    assert worker.shutdown_snapshot()["active_session_count"] == 0


def test_terminal_recovery_rejects_missing_reconciliation_evidence():
    attempt = make_terminal_attempt()
    metadata = dict(attempt.metadata)
    metadata.pop("last_reconciled_at")
    attempt = replace(attempt, metadata=metadata)

    (
        worker,
        repository,
        orchestration,
        coordinator,
        executions,
        lease,
    ) = make_worker(attempt=attempt)

    with pytest.raises(
        HarnessWorkerError,
        match="Terminal recovery lacks valid reconciliation evidence",
    ):
        worker.recover_next_execution()

    assert orchestration.finalize_calls == []
    assert executions.poll_calls == []
    assert executions.start_calls == []
    assert coordinator.release_calls == []
    assert repository.update_calls == []


def test_terminal_recovery_finalization_failure_preserves_evidence_and_lease():
    attempt = make_terminal_attempt("succeeded")
    (
        worker,
        repository,
        orchestration,
        coordinator,
        executions,
        lease,
    ) = make_worker(attempt=attempt)
    orchestration.fail_finalize = True

    with pytest.raises(
        HarnessWorkerError,
        match="Terminal recovery finalization failed",
    ):
        worker.recover_next_execution()

    assert len(orchestration.finalize_calls) == 1
    assert executions.poll_calls == []
    assert executions.start_calls == []
    assert coordinator.release_calls == []
    assert repository.update_calls == []
    assert repository.attempt.status == AttemptStatus("succeeded")
    assert repository.attempt.metadata["last_reconciled_at"]
    assert repository.attempt.metadata["last_native_status"] == "succeeded"


def test_recovery_reattaches_existing_execution_without_dispatch():
    (
        worker,
        repository,
        orchestration,
        worker_coordinator,
        executions,
        lease,
    ) = make_worker()

    session = worker.recover_next_execution()

    assert session is not None
    assert session.lease is lease
    assert session.task_id == TASK_ID
    assert session.attempt_id == ATTEMPT_ID
    assert session.execution_id == EXECUTION_ID
    assert session.execution.harness_id == "codex"
    assert session.execution.native_session_id == SESSION_ID
    assert session.execution.metadata["recovered"] == "true"

    assert orchestration.claim_calls == [{
        "worker_id": "recovery-test-worker",
        "lease_seconds": 60,
    }]
    assert executions.poll_calls == [
        (TASK_ID, ATTEMPT_ID, "recovery:recovery-test-worker")
    ]
    assert executions.start_calls == []
    assert worker_coordinator.release_calls == []
    assert repository.update_calls == []


def test_failed_reattachment_preserves_evidence_and_never_releases_lease():
    (
        worker,
        repository,
        orchestration,
        worker_coordinator,
        executions,
        lease,
    ) = make_worker(poll_error=RuntimeError("native process unavailable"))

    with pytest.raises(HarnessWorkerError, match="could not be safely reattached"):
        worker.recover_next_execution()

    assert len(orchestration.claim_calls) == 1
    assert len(executions.poll_calls) == 1
    assert executions.start_calls == []
    assert worker_coordinator.release_calls == []

    assert repository.attempt.status == AttemptStatus.RUNNING
    assert repository.attempt.metadata.get("recovery_blocked") is not True
    assert repository.attempt.metadata["native_session_id"] == SESSION_ID
    assert repository.update_calls == []


def test_failed_reattachment_can_be_retried_without_persisting_a_permanent_block():
    (
        worker,
        repository,
        orchestration,
        worker_coordinator,
        executions,
        lease,
    ) = make_worker(poll_error=RuntimeError("native process unavailable"))

    repository.fail_update = True

    for _ in range(2):
        with pytest.raises(
            HarnessWorkerError,
            match="execution evidence was preserved",
        ):
            worker.recover_next_execution()

    assert len(orchestration.claim_calls) == 2
    assert len(executions.poll_calls) == 2
    assert repository.update_calls == []
    assert repository.attempt.metadata.get("recovery_blocked") is not True
    assert executions.start_calls == []
    assert worker_coordinator.release_calls == []


def test_ineligible_attempt_preserves_evidence_without_poll_or_dispatch():
    attempt = make_attempt()
    attempt = replace(
        attempt,
        metadata={
            **attempt.metadata,
            "native_session_id": "",
        },
    )
    (
        worker,
        repository,
        orchestration,
        worker_coordinator,
        executions,
        lease,
    ) = make_worker(attempt=attempt)

    with pytest.raises(
        HarnessWorkerError,
        match="Persisted execution identity is incomplete",
    ):
        worker.recover_next_execution()

    assert executions.poll_calls == []
    assert executions.start_calls == []
    assert worker_coordinator.release_calls == []
    assert repository.attempt.metadata.get("recovery_blocked") is not True
    assert repository.attempt.metadata["native_session_id"] == ""
    assert repository.update_calls == []


def test_no_recoverable_task_returns_none_without_side_effects():
    (
        worker,
        repository,
        orchestration,
        worker_coordinator,
        executions,
        lease,
    ) = make_worker()

    orchestration.lease = None

    assert worker.recover_next_execution() is None
    assert executions.poll_calls == []
    assert executions.start_calls == []
    assert worker_coordinator.release_calls == []
    assert repository.update_calls == []


def test_claim_and_dispatch_task_read_failure_preserves_lease():
    lease = SimpleNamespace(task_id=TASK_ID)

    class FailingRepository:
        def get_task(self, task_id):
            raise RuntimeError("simulated database interruption")

        def get_attempts(self, task_id):
            pytest.fail(
                "Attempt lookup must not run without an attempt ID."
            )

    worker = object.__new__(HarnessWorker)
    worker._orchestration = SimpleNamespace(
        claim_next_task=lambda **kwargs: lease,
    )
    worker._repository = FailingRepository()
    worker._worker_id = "recovery-test-worker"
    worker._lease_seconds = 60

    with pytest.raises(
        HarnessWorkerError,
        match="Dispatch failed: RuntimeError",
    ):
        worker.claim_and_dispatch()



def test_shutdown_blocks_new_claims_but_allows_existing_recovery():
    worker, repository, orchestration, coordinator, executions, lease = (
        make_worker()
    )
    snapshot = worker.request_shutdown()

    assert snapshot["shutdown_requested"] is True
    assert snapshot["accepting_work"] is False
    assert snapshot["can_exit"] is True
    assert worker.claim_and_dispatch() is None
    assert orchestration.claim_calls == []

    session = worker.recover_next_execution()
    assert session is not None
    assert session.execution_id == EXECUTION_ID
    assert executions.start_calls == []
    assert coordinator.release_calls == []


def test_health_snapshot_tracks_recovered_session_without_lease_token():
    worker, repository, orchestration, coordinator, executions, lease = (
        make_worker()
    )
    session = worker.recover_next_execution()
    snapshot = worker.health_snapshot()
    rendered = repr(snapshot)

    assert snapshot["active_session_count"] == 1
    assert snapshot["active_sessions"][0]["task_id"] == TASK_ID
    assert session.execution_id == EXECUTION_ID
    assert "test-lease-token" not in rendered
    assert "token" not in rendered.lower()


def test_stuck_execution_is_advisory_and_does_not_cancel_or_release():
    worker, repository, orchestration, coordinator, executions, lease = (
        make_worker()
    )
    worker.recover_next_execution()

    old = datetime(2020, 1, 1, tzinfo=timezone.utc)
    executions.execution_snapshot = lambda task_id, attempt_id: {
        "status": "running",
        "execution_id": EXECUTION_ID,
        "started_at": old.isoformat(),
        "last_reconciled_at": old.isoformat(),
    }

    snapshot = worker.health_snapshot(stuck_after_seconds=60)
    item = snapshot["active_sessions"][0]

    assert item["classification"] == "suspected_stuck"
    assert item["intervention"] == "none"
    assert coordinator.release_calls == []
    assert executions.cancel_calls == []
    assert executions.start_calls == []


def test_health_snapshot_rejects_invalid_stuck_threshold():
    worker, *_ = make_worker()

    with pytest.raises(ValueError):
        worker.health_snapshot(stuck_after_seconds=0)

    with pytest.raises(ValueError):
        worker.health_snapshot(stuck_after_seconds=True)


def test_shutdown_snapshot_requires_no_active_sessions_before_exit():
    worker, repository, orchestration, coordinator, executions, lease = (
        make_worker()
    )
    worker.recover_next_execution()
    snapshot = worker.request_shutdown()

    assert snapshot["active_session_count"] == 1
    assert snapshot["can_exit"] is False
    assert coordinator.release_calls == []

def test_stale_session_cleanup_does_not_remove_newer_heartbeat_session():
    worker, *_ = make_worker()

    original = worker.recover_next_execution()
    assert original is not None

    worker._orchestration.heartbeat = lambda lease, **kwargs: lease
    renewed = worker.heartbeat(original)

    assert renewed is not original
    assert worker._active_sessions[(original.task_id, original.attempt_id)] is renewed

    worker._forget_session(original)

    assert worker._active_sessions[(original.task_id, original.attempt_id)] is renewed

    worker._forget_session(renewed)

    assert (original.task_id, original.attempt_id) not in worker._active_sessions


def test_adapter_recovery_rebuilds_request_and_restores_existing_execution_before_poll():
    persisted_metadata = {
        "dispatch_state": "started",
        "harness_execution_id": EXECUTION_ID,
        "adapter_execution_key": "opaque-authenticated-reference",
    }
    worker, repository, orchestration, worker_coordinator, executions, lease = make_worker(
        attempt=make_attempt(persisted_metadata),
    )
    task = repository.task
    task.request = SimpleNamespace(project_id=None, checkout_id=None)
    repository.list_events = lambda task_id: ()
    events = []
    worker._context_builder = lambda _task, events=None: SimpleNamespace(
        project_id=None, checkout_location_id=None,
    )
    worker._request_factory = lambda current_task, current_attempt, **kwargs: HarnessExecutionRequest(
        task_id=str(current_task.id), attempt_id=str(current_attempt.id),
        role_id="implementer", prompt="resume existing work",
        metadata={"harness_id": "codex"},
    )

    def restore(request, *, actor):
        events.append(("restore", request.task_id, request.attempt_id, actor))
        return HarnessExecution(
            execution_id=EXECUTION_ID, harness_id="codex",
            task_id=TASK_ID, attempt_id=ATTEMPT_ID, status="running",
            native_session_id=SESSION_ID,
        )

    def poll(task_id, attempt_id, *, actor):
        events.append(("poll", task_id, attempt_id, actor))
        return SimpleNamespace(status="running")

    executions.restore_existing = restore
    executions.validate_recovery_identity = lambda _harness, metadata: (
        metadata.get("adapter_execution_key") == "opaque-authenticated-reference"
    )
    executions.poll = poll

    session = worker.recover_next_execution()

    assert session is not None
    assert session.execution_id == EXECUTION_ID
    assert session.execution.native_session_id == SESSION_ID
    assert session.execution.metadata["recovered"] == "true"
    assert "process_id" not in session.execution.metadata
    assert "manifest_path" not in session.execution.metadata
    assert events[0] == ("restore", TASK_ID, ATTEMPT_ID, "recovery:recovery-test-worker")
    assert events[1][0] == "poll"
    assert executions.start_calls == []


def test_adapter_recovery_rejects_invalid_identity_before_restore():
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": EXECUTION_ID,
        "adapter_execution_key": "",
    }
    worker, repository, orchestration, worker_coordinator, executions, lease = make_worker(
        attempt=make_attempt(metadata),
    )
    executions.restore_existing = lambda *_args, **_kwargs: pytest.fail(
        "An invalid adapter identity must not reach restoration."
    )
    executions.validate_recovery_identity = lambda _harness, metadata: bool(
        metadata.get("adapter_execution_key")
    )

    with pytest.raises(HarnessWorkerError, match="Persisted execution identity is incomplete"):
        worker.recover_next_execution()

    assert executions.poll_calls == []
    assert executions.start_calls == []


def test_terminal_finalization_check_accepts_already_finalized_current_attempt():
    attempt = make_terminal_attempt("succeeded")
    (
        worker,
        repository,
        orchestration,
        coordinator,
        executions,
        lease,
    ) = make_worker(attempt=attempt)
    repository.task.status = TaskStatus.COMPLETED

    assert worker._task_attempt_is_finalized(TASK_ID, ATTEMPT_ID) is True
    assert orchestration.finalize_calls == []


def test_terminal_finalization_check_rejects_nonterminal_task():
    attempt = make_terminal_attempt("succeeded")
    (
        worker,
        repository,
        orchestration,
        coordinator,
        executions,
        lease,
    ) = make_worker(attempt=attempt)

    assert worker._task_attempt_is_finalized(TASK_ID, ATTEMPT_ID) is False



def test_worker_preserves_bounded_execution_ack_failure_stage():
    from integrations.execution import HarnessExecutionCoordinatorError

    worker = object.__new__(HarnessWorker)

    class FailingExecutions:
        def acknowledge_completion(self, task_id, attempt_id):
            raise HarnessExecutionCoordinatorError(
                "Execution completion acknowledgement failed: "
                "AdapterCompletionError: remote acknowledgement was rejected."
            )

    worker._executions = FailingExecutions()
    worker._completion_ack_pending = {(TASK_ID, ATTEMPT_ID)}
    worker._completion_affinity_finished = set()
    session = SimpleNamespace(
        task_id=TASK_ID,
        attempt_id=ATTEMPT_ID,
        execution_id=EXECUTION_ID,
    )

    with pytest.raises(
        HarnessWorkerError,
        match=r"Execution completion acknowledgement failed: AdapterCompletionError",
    ):
        worker._acknowledge_execution_completion(session)


def test_shared_execution_layers_have_no_platform_or_harness_specific_branches():
    root = Path(__file__).parents[1]
    shared_files = (
        root / "core" / "orchestrator" / "workers.py",
        root / "integrations" / "worker.py",
        root / "integrations" / "execution.py",
        root / "integrations" / "hermes.py",
        root / "integrations" / "omp.py",
    )
    for path in shared_files:
        source = path.read_text(encoding="utf-8").lower()
        assert "integrations.windows_" not in source
        assert "detached_windows_supervisor" not in source
        assert "supervisor_pid" not in source
        assert "supervisor_endpoint_id" not in source
        assert "supervisor_root_id" not in source
        assert "harness_id == \"codex\"" not in source
        assert "harness_id == \"hermes\"" not in source
        assert "harness_id == \"omp\"" not in source


def test_lost_worker_lease_reconciles_terminal_attempt_without_redispatch():
    (
        worker, repository, orchestration, coordinator, executions, lease,
    ) = make_worker()
    session = worker.recover_next_execution()
    assert session is not None
    # Recovery may seed the ordinary completion-ACK retry path; this test
    # specifically exercises the heartbeat-loss branch instead.
    worker._terminal_ack_pending.clear()

    intent_calls = []
    executions.persist_completion_ack_intent = (
        lambda task_id, attempt_id: intent_calls.append((task_id, attempt_id))
    )
    worker.heartbeat = lambda _session: (_ for _ in ()).throw(
        HarnessWorkerError("lease expired")
    )
    recovery_calls = []
    worker.recover_next_execution = lambda *, task_id=None: (
        recovery_calls.append(task_id) or None
    )
    worker._task_attempt_is_finalized = lambda task_id, attempt_id: (
        task_id == TASK_ID and attempt_id == ATTEMPT_ID
    )
    terminal_result = SimpleNamespace(status="succeeded")
    ack_calls = []
    def retry_after_recovery(current):
        ack_calls.append(current)
        return None if len(ack_calls) == 1 else terminal_result
    worker._retry_completion_acknowledgement = retry_after_recovery

    returned_session, result = worker.poll(session)

    assert returned_session is session
    assert result is terminal_result
    assert intent_calls == [(TASK_ID, ATTEMPT_ID)]
    assert recovery_calls == [TASK_ID]
    # poll() checks for pre-existing pending ACK work before heartbeat,
    # then retries once more after lease-loss recovery has finalized the task.
    assert ack_calls == [session, session]
    assert worker.shutdown_snapshot()["active_session_count"] == 0
    assert executions.start_calls == []


def test_lost_worker_lease_does_not_ack_when_terminal_recovery_is_incomplete():
    (
        worker, repository, orchestration, coordinator, executions, lease,
    ) = make_worker()
    session = worker.recover_next_execution()
    assert session is not None
    worker._terminal_ack_pending.clear()

    executions.persist_completion_ack_intent = lambda *_args: True
    worker.heartbeat = lambda _session: (_ for _ in ()).throw(
        HarnessWorkerError("lease expired")
    )
    worker.recover_next_execution = lambda *, task_id=None: None
    worker._task_attempt_is_finalized = lambda *_args: False
    ack_calls = []
    worker._retry_completion_acknowledgement = lambda current: (
        ack_calls.append(current) or None
    )

    with pytest.raises(
        HarnessWorkerError,
        match="terminal execution recovery could not safely finalize",
    ):
        worker.poll(session)

    # The initial retry check is allowed; no post-recovery ACK retry may run.
    assert ack_calls == [session]
    assert worker.shutdown_snapshot()["active_session_count"] == 1
    assert executions.start_calls == []

def test_lost_worker_lease_reattaches_live_execution_without_redispatch():
    (
        worker, repository, orchestration, coordinator, executions, old_lease,
    ) = make_worker()
    session = worker.recover_next_execution()
    assert session is not None
    worker._terminal_ack_pending.clear()

    fresh_lease = SimpleNamespace(
        task_id=old_lease.task_id,
        worker_id=old_lease.worker_id,
        token="fresh-recovery-lease-token",
    )
    original_recover = worker.recover_next_execution
    recovery_calls = []

    def recover_same_execution(*, task_id=None):
        recovery_calls.append(task_id)
        orchestration.lease = fresh_lease
        return original_recover(task_id=task_id)

    original_heartbeat = worker.heartbeat
    heartbeat_calls = []

    def lose_old_lease_then_continue(current):
        heartbeat_calls.append(current)
        if current is session:
            raise HarnessWorkerError("lease expired")
        return current

    worker.recover_next_execution = recover_same_execution
    worker.heartbeat = lose_old_lease_then_continue
    intent_calls = []
    executions.persist_completion_ack_intent = (
        lambda *args: intent_calls.append(args)
    )

    latest, result = worker.poll(session)

    assert recovery_calls == [TASK_ID]
    assert latest.lease is fresh_lease
    assert latest.task_id == TASK_ID
    assert latest.attempt_id == ATTEMPT_ID
    assert result.status == "running"
    assert heartbeat_calls[0] is session
    assert heartbeat_calls[1] is latest
    assert intent_calls == []
    assert executions.start_calls == []
    assert executions.poll_calls[-1] == (
        TASK_ID, ATTEMPT_ID, "recovery:recovery-test-worker"
    ) or executions.poll_calls[-1] == (
        TASK_ID, ATTEMPT_ID, "recovery-test-worker"
    )
    assert worker.shutdown_snapshot()["active_session_count"] == 1


def test_lost_worker_lease_rejects_recovery_of_a_different_attempt():
    (
        worker, repository, orchestration, coordinator, executions, lease,
    ) = make_worker()
    session = worker.recover_next_execution()
    assert session is not None
    worker._terminal_ack_pending.clear()

    worker.heartbeat = lambda _session: (_ for _ in ()).throw(
        HarnessWorkerError("lease expired")
    )
    wrong_attempt = replace(session, attempt_id="another-attempt")
    worker.recover_next_execution = lambda *, task_id=None: wrong_attempt

    with pytest.raises(
        HarnessWorkerError,
        match="existing execution recovery could not safely reattach",
    ):
        worker.poll(session)

    assert executions.start_calls == []
    assert worker.shutdown_snapshot()["active_session_count"] == 1

