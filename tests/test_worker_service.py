from __future__ import annotations

from dataclasses import dataclass

import pytest

from integrations.worker import HarnessWorkerError
from integrations.worker_service import WorkerService, WorkerServiceError


@dataclass
class Session:
    task_id: str
    attempt_id: str


@dataclass
class Result:
    status: str


class FakeWorker:
    def __init__(self, *, recover=(), dispatch=(), poll_status="running"):
        self.recoveries = list(recover)
        self.dispatches = list(dispatch)
        self.poll_status = poll_status
        self.polled = []
        self.shutdown_requested = False
        self.accepting_work = True

    def recover_next_execution(self):
        return self.recoveries.pop(0) if self.recoveries else None

    def claim_and_dispatch(self):
        if not self.accepting_work or not self.dispatches:
            return None
        return self.dispatches.pop(0)

    def poll(self, session):
        self.polled.append(session)
        return session, Result(self.poll_status)

    def request_shutdown(self):
        self.shutdown_requested = True
        self.accepting_work = False
        return self.shutdown_snapshot()

    def shutdown_snapshot(self):
        return {
            "worker_id": "worker-test",
            "accepting_work": self.accepting_work,
            "active_session_count": 0,
            "can_exit": True,
        }

    def health_snapshot(self):
        return {"healthy": True}


def test_startup_is_ready_without_claiming_work():
    worker = FakeWorker(dispatch=[Session("task-1", "attempt-1")])
    service = WorkerService(worker)

    snapshot = service.start()

    assert snapshot["state"] == "running"
    assert snapshot["ready"] is True
    assert snapshot["dispatched"] == 0
    assert service.run_once()["dispatched"] == 1


def test_recovery_is_bounded_and_precedes_new_dispatch():
    recovered = [
        Session("task-r1", "attempt-r1"),
        Session("task-r2", "attempt-r2"),
        Session("task-r3", "attempt-r3"),
    ]
    worker = FakeWorker(
        recover=recovered,
        dispatch=[Session("task-new", "attempt-new")],
    )
    service = WorkerService(
        worker,
        max_active_executions=4,
        max_recoveries_per_cycle=2,
    )
    service.start()

    snapshot = service.run_once()

    assert snapshot["recovered"] == 2
    assert snapshot["dispatched"] == 1
    assert snapshot["active_execution_count"] == 3
    # Newly dispatched sessions are first polled on the next cycle.
    assert [item.task_id for item in worker.polled] == [
        "task-r1", "task-r2"
    ]
    next_snapshot = service.run_once()
    # The third persisted execution is recovered on cycle two, then all
    # supervised sessions (including the new dispatch) are polled.
    assert next_snapshot["recovered"] == 3
    assert next_snapshot["active_execution_count"] == 4
    assert [item.task_id for item in worker.polled] == [
        "task-r1", "task-r2", "task-r1", "task-r2", "task-new", "task-r3"
    ]


def test_terminal_poll_completes_session_and_shutdown_drains():
    worker = FakeWorker(
        dispatch=[Session("task-1", "attempt-1")],
        poll_status="completed",
    )
    service = WorkerService(worker)
    service.start()
    service.run_once()

    service.request_shutdown()
    snapshot = service.run_once()

    assert worker.shutdown_requested is True
    assert snapshot["state"] == "stopped"
    assert snapshot["ready"] is False
    assert snapshot["active_execution_count"] == 0
    assert snapshot["can_exit"] is True
    assert snapshot["completed"] == 1


def test_shutdown_does_not_claim_new_work():
    worker = FakeWorker(dispatch=[Session("task-1", "attempt-1")])
    service = WorkerService(worker)
    service.start()
    service.request_shutdown()

    snapshot = service.run_once()

    assert snapshot["state"] == "stopped"
    assert snapshot["dispatched"] == 0


def test_run_once_requires_started_service():
    service = WorkerService(FakeWorker())

    with pytest.raises(WorkerServiceError):
        service.run_once()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"poll_interval_seconds": 0},
        {"poll_interval_seconds": float("nan")},
        {"poll_interval_seconds": float("inf")},
        {"poll_interval_seconds": float("-inf")},
        {"poll_interval_seconds": 10**1000},
        {"max_active_executions": 0},
        {"max_recoveries_per_cycle": 0},
        {"max_consecutive_failures": 0},
        {"maximum_backoff_seconds": 0.1},
        {"maximum_backoff_seconds": float("nan")},
        {"maximum_backoff_seconds": float("inf")},
        {"maximum_backoff_seconds": float("-inf")},
        {"maximum_backoff_seconds": 10**1000},
        {"idle_timeout_seconds": 0},
    ],
)
def test_configuration_is_validated(kwargs):
    with pytest.raises(ValueError):
        WorkerService(FakeWorker(), **kwargs)


def test_run_forever_exits_after_idle_timeout():
    worker = FakeWorker()
    service = WorkerService(
        worker,
        poll_interval_seconds=0.001,
        maximum_backoff_seconds=0.001,
        idle_timeout_seconds=0.01,
    )

    snapshot = service.run_forever()

    assert snapshot["state"] == "stopped"
    assert snapshot["can_exit"] is True
    assert snapshot["idle_timeout_seconds"] == 0.01
    assert worker.shutdown_requested is True


def test_run_forever_does_not_idle_exit_while_execution_is_active():
    class SlowCompletionWorker(FakeWorker):
        def __init__(self):
            super().__init__(dispatch=[Session("task-1", "attempt-1")])
            self.poll_count = 0

        def poll(self, session):
            self.poll_count += 1
            self.polled.append(session)
            status = "completed" if self.poll_count >= 5 else "running"
            return session, Result(status)

    worker = SlowCompletionWorker()
    service = WorkerService(
        worker,
        poll_interval_seconds=0.01,
        maximum_backoff_seconds=0.01,
        idle_timeout_seconds=0.02,
    )

    snapshot = service.run_forever()

    assert snapshot["state"] == "stopped"
    assert snapshot["dispatched"] == 1
    assert snapshot["completed"] == 1
    assert worker.poll_count >= 5
    assert snapshot["can_exit"] is True


def test_run_forever_stops_after_bounded_consecutive_failures():
    class FailingWorker(FakeWorker):
        def recover_next_execution(self):
            raise RuntimeError("temporary storage failure")

    worker = FailingWorker()
    service = WorkerService(
        worker,
        poll_interval_seconds=0.001,
        maximum_backoff_seconds=0.001,
        max_consecutive_failures=2,
    )

    snapshot = service.run_forever()

    assert snapshot["state"] == "failed"
    assert snapshot["ready"] is False
    assert snapshot["consecutive_failures"] == 2
    assert snapshot["last_error"] == "RuntimeError"
    assert worker.shutdown_requested is True



def test_transient_recovery_error_clears_after_successful_reattachment():
    recovered = Session("task-recovered", "attempt-recovered")

    class TransientRecoveryWorker(FakeWorker):
        def __init__(self):
            super().__init__()
            self.recovery_calls = 0

        def recover_next_execution(self):
            self.recovery_calls += 1
            if self.recovery_calls == 1:
                raise HarnessWorkerError("temporary reattachment failure")
            if self.recovery_calls == 2:
                return recovered
            return None

    worker = TransientRecoveryWorker()
    service = WorkerService(worker, max_recoveries_per_cycle=1)
    service.start()

    deferred = service.run_once()
    assert deferred["recovery_deferred"] is True
    assert deferred["deferred_recoveries"] == 1
    assert deferred["recovered"] == 0
    assert deferred["last_recovery_error"] == "temporary reattachment failure"
    assert deferred["last_recovery_error_type"] == "HarnessWorkerError"
    assert deferred["last_recovery_outcome"] == "deferred"
    assert deferred["last_recovery_at"] is not None

    recovered_snapshot = service.run_once()
    assert recovered_snapshot["recovery_deferred"] is False
    assert recovered_snapshot["deferred_recoveries"] == 1
    assert recovered_snapshot["recovered"] == 1
    assert recovered_snapshot["last_recovery_error"] is None
    assert recovered_snapshot["last_recovery_error_type"] is None
    assert recovered_snapshot["last_recovery_outcome"] == "reattached"
    assert recovered_snapshot["active_execution_count"] == 1
    assert worker.polled == [recovered]


def test_empty_recovery_scan_preserves_last_actionable_error():
    class RecoveryThenNoWorkWorker(FakeWorker):
        def __init__(self):
            super().__init__()
            self.recovery_calls = 0

        def recover_next_execution(self):
            self.recovery_calls += 1
            if self.recovery_calls == 1:
                raise HarnessWorkerError("temporary reconciliation failure")
            return None

    worker = RecoveryThenNoWorkWorker()
    service = WorkerService(worker)
    service.start()

    deferred = service.run_once()
    assert deferred["last_recovery_error"] == "temporary reconciliation failure"
    assert deferred["last_recovery_error_type"] == "HarnessWorkerError"
    assert deferred["last_recovery_outcome"] == "deferred"
    assert deferred["deferred_recoveries"] == 1

    clean_scan = service.run_once()
    assert clean_scan["recovery_deferred"] is False
    assert clean_scan["last_recovery_error"] == "temporary reconciliation failure"
    assert clean_scan["last_recovery_error_type"] == "HarnessWorkerError"
    assert clean_scan["last_recovery_outcome"] == "no_recoverable_execution"
    assert clean_scan["last_recovery_at"] is not None
    assert clean_scan["deferred_recoveries"] == 1


def test_task_scoped_recovery_error_is_deferred_without_stopping_dispatch():
    class DeferredRecoveryWorker(FakeWorker):
        def recover_next_execution(self):
            raise HarnessWorkerError(
                "Persisted execution requires manual reconciliation."
            )

    worker = DeferredRecoveryWorker(
        dispatch=[Session("task-new", "attempt-new")]
    )
    service = WorkerService(worker, max_consecutive_failures=1)
    service.start()

    snapshot = service.run_once()

    assert snapshot["state"] == "running"
    assert snapshot["ready"] is True
    assert snapshot["recovery_deferred"] is True
    assert snapshot["deferred_recoveries"] == 1
    assert snapshot["last_recovery_error"] == (
        "Persisted execution requires manual reconciliation."
    )
    assert snapshot["last_recovery_error_type"] == "HarnessWorkerError"
    assert snapshot["last_recovery_outcome"] == "deferred"
    assert snapshot["consecutive_failures"] == 0
    assert snapshot["last_error"] is None
    assert snapshot["dispatched"] == 1
    assert snapshot["active_execution_count"] == 1


def test_startup_recovery_runs_before_worker_becomes_ready():
    events = []
    worker = FakeWorker()
    service = WorkerService(
        worker,
        startup_recovery=lambda: events.append("recovered"),
    )

    snapshot = service.start()

    assert events == ["recovered"]
    assert snapshot["state"] == "running"
    assert snapshot["ready"] is True
    assert service.start()["state"] == "running"
    assert events == ["recovered"]


def test_failed_startup_recovery_keeps_service_unready_and_can_retry():
    calls = []

    def recover():
        calls.append("attempt")
        if len(calls) == 1:
            raise RuntimeError("database unavailable")

    service = WorkerService(FakeWorker(), startup_recovery=recover)

    with pytest.raises(RuntimeError):
        service.start()
    assert service.snapshot()["state"] == "created"
    assert service.snapshot()["ready"] is False

    snapshot = service.start()
    assert calls == ["attempt", "attempt"]
    assert snapshot["state"] == "running"
    assert snapshot["ready"] is True


def test_pre_readiness_recovery_restores_sessions_before_service_is_ready():
    recovered = Session("task-existing", "attempt-existing")
    events = []

    class ObservedWorker(FakeWorker):
        def recover_next_execution(self):
            events.append("restore")
            return super().recover_next_execution()

    worker = ObservedWorker(recover=[recovered])
    service = WorkerService(
        worker, recover_before_ready=True,
        startup_recovery=lambda: events.append("ack-recovery"),
        max_recoveries_per_cycle=2, max_active_executions=2,
    )
    snapshot = service.start()

    assert events == ["ack-recovery", "restore", "restore"]
    assert snapshot["ready"] is True
    assert snapshot["active_execution_count"] == 1
    assert snapshot["active_task_ids"] == ["task-existing"]
    assert snapshot["recovered"] == 1



def test_partial_pre_readiness_recovery_is_preserved_across_start_retry():
    recovered = Session("task-before-failure", "attempt-before-failure")

    class IntermittentRecoveryWorker(FakeWorker):
        def __init__(self):
            super().__init__()
            self.recovery_calls = 0

        def recover_next_execution(self):
            self.recovery_calls += 1
            if self.recovery_calls == 1:
                return recovered
            if self.recovery_calls == 2:
                raise HarnessWorkerError("temporary supervisor reconnect failure")
            return None

    worker = IntermittentRecoveryWorker()
    service = WorkerService(
        worker,
        recover_before_ready=True,
        max_active_executions=2,
        max_recoveries_per_cycle=2,
    )

    with pytest.raises(
        HarnessWorkerError,
        match="temporary supervisor reconnect failure",
    ):
        service.start()

    failed_snapshot = service.snapshot()
    assert failed_snapshot["state"] == "created"
    assert failed_snapshot["ready"] is False
    assert failed_snapshot["active_execution_count"] == 1
    assert failed_snapshot["active_task_ids"] == ["task-before-failure"]
    assert worker.polled == []

    ready_snapshot = service.start()
    assert ready_snapshot["state"] == "running"
    assert ready_snapshot["ready"] is True
    assert ready_snapshot["active_execution_count"] == 1
    assert ready_snapshot["recovered"] == 1
    # The retained session consumes one slot, so retry scans only one more item.
    assert worker.recovery_calls == 3
    assert worker.polled == []

    service.run_once()
    assert worker.polled == [recovered]

def test_pre_readiness_recovery_failure_keeps_service_unready():
    class FailingRecoveryWorker(FakeWorker):
        def recover_next_execution(self):
            raise HarnessWorkerError("supervisor reconnect failed")

    service = WorkerService(FailingRecoveryWorker(), recover_before_ready=True)
    with pytest.raises(HarnessWorkerError):
        service.start()
    assert service.snapshot()["state"] == "created"
    assert service.snapshot()["ready"] is False



def test_worker_failure_health_preserves_safe_harness_worker_diagnostic():
    class FailingPollWorker(FakeWorker):
        def poll(self, session):
            raise HarnessWorkerError(
                "Task finalization succeeded but supervisor acknowledgement remains pending; "
                "retry reconciliation without releasing or reacquiring the task lease."
            )

    worker = FailingPollWorker(recover=[Session("task", "attempt")])
    service = WorkerService(worker, max_consecutive_failures=1)
    service.start()

    snapshot = service.run_forever()
    assert snapshot["state"] == "failed"
    assert snapshot["last_error"] == (
        "Task finalization succeeded but supervisor acknowledgement remains pending; "
        "retry reconciliation without releasing or reacquiring the task lease."
    )



def test_duplicate_recovery_session_does_not_replace_active_session():
    recovered = Session("task-recovered", "attempt-recovered")

    class DuplicateRecoveryWorker(FakeWorker):
        def __init__(self):
            super().__init__()
            self.recovery_calls = 0

        def recover_next_execution(self):
            self.recovery_calls += 1
            if self.recovery_calls == 1:
                return recovered
            if self.recovery_calls == 2:
                return None
            return Session("task-recovered", "attempt-recovered")

    worker = DuplicateRecoveryWorker()
    service = WorkerService(worker, max_active_executions=3)
    service.start()

    first = service.run_once()
    assert first["recovered"] == 1
    assert first["active_execution_count"] == 1

    duplicate_scan = service.run_once()

    snapshot = service.snapshot()
    assert duplicate_scan["recovery_deferred"] is True
    assert snapshot["deferred_recoveries"] == 1
    assert snapshot["last_recovery_error"] == (
        "Recovery returned an execution that is already supervised; "
        "the existing session was retained."
    )
    assert snapshot["last_recovery_error_type"] == "HarnessWorkerError"
    assert snapshot["last_recovery_outcome"] == "deferred"
    assert snapshot["active_execution_count"] == 1
    assert snapshot["recovered"] == 1
    assert service._sessions[("task-recovered", "attempt-recovered")] is recovered


def test_duplicate_dispatch_session_is_rejected_and_dispatch_is_bounded():
    duplicate = Session("task-duplicate", "attempt-duplicate")
    worker = FakeWorker(
        dispatch=[
            duplicate,
            Session("task-duplicate", "attempt-duplicate"),
            Session("task-never-claimed", "attempt-never-claimed"),
        ]
    )
    service = WorkerService(worker, max_active_executions=3)
    service.start()

    with pytest.raises(WorkerServiceError, match="already supervised"):
        service.run_once()

    snapshot = service.snapshot()
    assert snapshot["active_execution_count"] == 1
    assert snapshot["dispatched"] == 1
    assert service._sessions[("task-duplicate", "attempt-duplicate")] is duplicate
    # The duplicate result terminates this cycle; later queued results are untouched.
    assert len(worker.dispatches) == 1


def test_successful_actions_are_counted_even_when_a_later_cycle_step_fails():
    dispatched = Session("task-dispatched", "attempt-dispatched")

    class PollFailureWorker(FakeWorker):
        def __init__(self):
            super().__init__(dispatch=[dispatched])
            self.poll_calls = 0

        def poll(self, session):
            self.poll_calls += 1
            if self.poll_calls > 0:
                raise RuntimeError("temporary poll failure")

    worker = PollFailureWorker()
    service = WorkerService(worker)
    service.start()
    service.run_once()  # Register the session before the next cycle polls it.

    with pytest.raises(RuntimeError, match="temporary poll failure"):
        service.run_once()

    snapshot = service.snapshot()
    assert snapshot["active_execution_count"] == 1
    assert snapshot["dispatched"] == 1



def test_recovery_diagnostic_is_bounded_and_whitespace_normalized():
    long_message = "safe diagnostic " * 100

    class SafeDiagnosticWorker(FakeWorker):
        def recover_next_execution(self):
            raise HarnessWorkerError("  " + long_message)

    service = WorkerService(SafeDiagnosticWorker())
    service.start()
    snapshot = service.run_once()

    assert snapshot["last_recovery_error"] is not None
    assert len(snapshot["last_recovery_error"]) <= 800
    assert snapshot["last_recovery_error"].startswith("safe diagnostic")
    assert snapshot["last_recovery_error_type"] == "HarnessWorkerError"
    assert snapshot["last_recovery_outcome"] == "deferred"
