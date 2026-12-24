
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest

from core.orchestrator.models import TaskStatus
from core.orchestrator.planning import (
    EscalationDecision,
    ExecutionPlan,
    RetryDecision,
    RoleAssignment,
    RouteDecision,
    RoutingCandidate,
)
from core.orchestrator.service import (
    OrchestrationService,
    OrchestrationServiceError,
)
from core.orchestrator.workers import WorkerCoordinator


TASK_ID = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
ATTEMPT_ID = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
NOW = datetime.now(timezone.utc)


class FakeCursor:
    def __init__(
        self,
        *,
        task_status="waiting",
        expired_rows=(),
        attempt_row=None,
        event_exists=False,
        delete_count=1,
    ):
        self.task_status = task_status
        self.expired_rows = list(expired_rows)
        self.active_row = None
        self.attempt_row = attempt_row
        self.event_exists = event_exists
        self.delete_count = delete_count
        self.last_sql = ""
        self.rowcount = -1
        self.calls = []
        self.insert_params = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.last_sql = " ".join(sql.split())
        self.calls.append((self.last_sql, params))
        self.rowcount = -1

        if "SELECT status, version, current_attempt_id" in self.last_sql:
            task_id = str(params[0]) if params else None
            self.active_row = next(
                (row for row in self.expired_rows if str(row[0]) == task_id),
                None,
            )
        elif "INSERT INTO" in self.last_sql:
            self.insert_params.append(params)
            self.rowcount = 1
        elif "DELETE FROM" in self.last_sql:
            self.rowcount = self.delete_count
        elif "UPDATE " in self.last_sql:
            self.rowcount = 1

    def fetchone(self):
        sql = self.last_sql

        if "SELECT status, version, current_attempt_id" in sql:
            row = self.active_row
            return (row[1], row[2], row[4]) if row is not None else None

        if "SELECT status FROM" in sql and "FOR UPDATE" in sql:
            return (self.task_status,)

        if "SELECT id, status, metadata" in sql:
            return self.attempt_row

        if (
            "SELECT worker_id, expires_at," in sql
            and "expires_at <= clock_timestamp()" in sql
        ):
            row = self.active_row
            return (row[3], row[5], True) if row is not None else None

        if "SELECT 1 FROM" in sql and "payload->>" in sql:
            return (1,) if self.event_exists else None

        if "COALESCE(MAX(sequence)" in sql:
            return (1,)

        return None

    def fetchall(self):
        if "SELECT task_id" in self.last_sql and "FROM" in self.last_sql:
            return [(row[0],) for row in self.expired_rows]
        return []
class FakeConnection:
    def __init__(self, cursor):
        self._cursor = cursor

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return self._cursor


class FakeDatabase:
    def __init__(self, cursor):
        self.cursor_instance = cursor
        self.purposes = []

    def connect(self, *, purpose):
        self.purposes.append(purpose)
        return FakeConnection(self.cursor_instance)


def make_worker_coordinator(cursor):
    coordinator = WorkerCoordinator.__new__(WorkerCoordinator)
    coordinator.database = FakeDatabase(cursor)
    coordinator._schema = '"public"'
    return coordinator


def test_release_refuses_executing_task():
    cursor = FakeCursor(task_status="executing")
    coordinator = make_worker_coordinator(cursor)
    lease = SimpleNamespace(
        task_id=TASK_ID,
        worker_id="worker-a",
        token="lease-token",
    )

    assert coordinator.release(lease) is False
    assert not any("DELETE FROM" in sql for sql, _ in cursor.calls)


def test_release_returns_false_for_missing_task():
    cursor = FakeCursor()
    cursor.fetchone = lambda: None
    coordinator = make_worker_coordinator(cursor)

    lease = SimpleNamespace(
        task_id=TASK_ID,
        worker_id="worker-a",
        token="lease-token",
    )

    assert coordinator.release(lease) is False
    assert not any("DELETE FROM" in sql for sql, _ in cursor.calls)


def test_release_deletes_matching_lease_for_nonexecuting_task():
    cursor = FakeCursor(task_status="waiting", delete_count=1)
    coordinator = make_worker_coordinator(cursor)
    lease = SimpleNamespace(
        task_id=TASK_ID,
        worker_id="worker-a",
        token="lease-token",
    )

    assert coordinator.release(lease) is True
    delete_calls = [
        params for sql, params in cursor.calls
        if "DELETE FROM" in sql
    ]
    assert len(delete_calls) == 1
    assert delete_calls[0][:3] == (
        str(TASK_ID), "worker-a", "lease-token"
    )


def test_release_returns_false_when_lease_delete_matches_nothing():
    cursor = FakeCursor(task_status="completed", delete_count=0)
    coordinator = make_worker_coordinator(cursor)
    lease = SimpleNamespace(
        task_id=TASK_ID,
        worker_id="worker-a",
        token="stale-token",
    )

    assert coordinator.release(lease) is False


def expired_row(status="executing", expires_at=None):
    return (
        TASK_ID,
        status,
        7,
        "old-worker",
        ATTEMPT_ID,
        expires_at or NOW - timedelta(minutes=5),
    )


def test_expired_executing_lease_is_retained_and_audited():
    metadata = {
        "dispatch_state": "started",
        "harness_execution_id": "execution-1",
        "native_process_id": "12345",
        "native_manifest_path": "C:/fake/manifest.json",
        "native_session_id": "session-1",
        "native_recovery_enabled": True,
    }
    cursor = FakeCursor(
        expired_rows=[expired_row()],
        attempt_row=(ATTEMPT_ID, "running", metadata, "codex"),
    )
    coordinator = make_worker_coordinator(cursor)

    cleaned = coordinator.recover_expired_leases()

    assert cleaned == ()
    assert not any(
        "DELETE FROM" in sql for sql, _ in cursor.calls
    )
    assert len(cursor.insert_params) == 1

    payload = json.loads(cursor.insert_params[0][7])
    assert payload["classification"] == "existing_recoverable_execution"
    assert payload["lease_retained"] is True
    assert payload["new_dispatch"] is False
    assert payload["native_process_stopped"] is False
    assert payload["recovery_action"] == "claim_existing_execution"


def test_expired_executing_lease_with_ambiguous_dispatch_is_retained():
    metadata = {"dispatch_state": "ambiguous"}
    cursor = FakeCursor(
        expired_rows=[expired_row()],
        attempt_row=(ATTEMPT_ID, "running", metadata),
    )
    coordinator = make_worker_coordinator(cursor)

    assert coordinator.recover_expired_leases() == ()
    assert not any("DELETE FROM" in sql for sql, _ in cursor.calls)

    payload = json.loads(cursor.insert_params[0][7])
    assert payload["classification"] == "ambiguous_dispatch"
    assert payload["lease_retained"] is True
    assert payload["new_dispatch"] is False
    assert payload["recovery_action"] == "manual_reconciliation_required"


def test_expired_executing_lease_with_blocked_attempt_is_retained():
    metadata = {
        "dispatch_state": "started",
        "recovery_blocked": True,
    }
    cursor = FakeCursor(
        expired_rows=[expired_row()],
        attempt_row=(ATTEMPT_ID, "running", metadata, "codex"),
    )
    coordinator = make_worker_coordinator(cursor)

    assert coordinator.recover_expired_leases() == ()
    payload = json.loads(cursor.insert_params[0][7])
    assert payload["classification"] == "recovery_already_blocked"
    assert payload["lease_retained"] is True


def test_expired_nonexecuting_lease_is_cleaned():
    cursor = FakeCursor(expired_rows=[expired_row("waiting")])
    coordinator = make_worker_coordinator(cursor)

    assert coordinator.recover_expired_leases() == (TASK_ID,)
    assert any(
        "DELETE FROM" in sql for sql, _ in cursor.calls
    )
    assert cursor.insert_params == []


def test_expired_executing_detection_event_is_deduplicated():
    metadata = {"dispatch_state": "ambiguous"}
    cursor = FakeCursor(
        expired_rows=[expired_row()],
        attempt_row=(ATTEMPT_ID, "running", metadata),
        event_exists=True,
    )
    coordinator = make_worker_coordinator(cursor)

    assert coordinator.recover_expired_leases() == ()
    assert cursor.insert_params == []


@pytest.mark.parametrize("limit", [0, -1, 501, True, 1.5])
def test_expired_lease_recovery_rejects_invalid_limit(limit):
    coordinator = make_worker_coordinator(FakeCursor())

    with pytest.raises(ValueError):
        coordinator.recover_expired_leases(limit=limit)


def make_task(
    *,
    status=TaskStatus.FAILED,
    attempt_count=1,
    current_attempt_id=ATTEMPT_ID,
    version=9,
):
    return SimpleNamespace(
        id=TASK_ID,
        status=status,
        attempt_count=attempt_count,
        current_attempt_id=current_attempt_id,
        version=version,
    )


class FakeTaskRepository:
    def __init__(self, task=None, attempts=()):
        self.task = task or make_task()
        self.attempts = list(attempts)
        self.scheduled = []
        self.events = []
        self.schedule_error = None
        self.event_error = None
        self.attempts_error = None

    def get_task(self, task_id):
        return self.task

    def get_attempts(self, task_id):
        if self.attempts_error:
            raise self.attempts_error
        return tuple(self.attempts)

    def schedule_retry(self, task_id, **kwargs):
        if self.schedule_error:
            raise self.schedule_error
        self.scheduled.append((task_id, kwargs))
        return SimpleNamespace(status=TaskStatus.READY)

    def append_event(self, task_id, **kwargs):
        if self.event_error:
            raise self.event_error
        self.events.append((task_id, kwargs))


def make_attempt(status="failed", category="timeout"):
    return SimpleNamespace(
        id=ATTEMPT_ID,
        status=SimpleNamespace(value=status),
        failure_category=category,
    )


def make_service(repo=None, controls=None, workers=None, **kwargs):
    repo = repo or FakeTaskRepository(
        attempts=[make_attempt()]
    )
    return OrchestrationService(
        task_repository=repo,
        control_service=controls,
        worker_coordinator=workers,
        **kwargs,
    ), repo


def test_retry_uses_persisted_failure_category_not_caller_claim():
    service, repo = make_service()

    result = service.retry_task(
        str(TASK_ID),
        failure_category="permanent-error",
        attempt_number=1,
    )

    assert result.decision.allowed is True
    assert len(repo.scheduled) == 1
    _, schedule = repo.scheduled[0]
    assert schedule["expected_version"] == 9
    assert schedule["payload"]["failure_category"] == "timeout"
    assert schedule["payload"]["next_attempt_number"] == 2


def test_retry_denies_nonretryable_persisted_failure():
    repo = FakeTaskRepository(
        attempts=[make_attempt(category="permanent-error")]
    )
    service, _ = make_service(repo)

    result = service.retry_task(
        str(TASK_ID),
        failure_category="timeout",
        attempt_number=1,
    )

    assert result.decision.allowed is False
    assert repo.scheduled == []


def test_retry_refuses_nonfailed_task():
    repo = FakeTaskRepository(
        task=make_task(status=TaskStatus.EXECUTING),
        attempts=[make_attempt()],
    )
    service, _ = make_service(repo)

    with pytest.raises(OrchestrationServiceError):
        service.retry_task(
            str(TASK_ID),
            failure_category="timeout",
            attempt_number=1,
        )

    assert repo.scheduled == []


def test_retry_refuses_attempt_number_that_understates_history():
    repo = FakeTaskRepository(
        task=make_task(attempt_count=2),
        attempts=[make_attempt()],
    )
    service, _ = make_service(repo)

    with pytest.raises(OrchestrationServiceError):
        service.retry_task(
            str(TASK_ID),
            failure_category="timeout",
            attempt_number=1,
        )

    assert repo.scheduled == []


def test_retry_refuses_missing_current_attempt():
    repo = FakeTaskRepository(
        task=make_task(current_attempt_id=None),
        attempts=[make_attempt()],
    )
    service, _ = make_service(repo)

    with pytest.raises(OrchestrationServiceError):
        service.retry_task(
            str(TASK_ID),
            failure_category="timeout",
            attempt_number=1,
        )


def test_retry_refuses_nonfailed_persisted_attempt():
    repo = FakeTaskRepository(
        attempts=[make_attempt(status="running")]
    )
    service, _ = make_service(repo)

    with pytest.raises(OrchestrationServiceError):
        service.retry_task(
            str(TASK_ID),
            failure_category="timeout",
            attempt_number=1,
        )

    assert repo.scheduled == []


def test_retry_repository_failure_is_wrapped():
    repo = FakeTaskRepository(attempts=[make_attempt()])
    repo.schedule_error = RuntimeError("synthetic schedule failure")
    service, _ = make_service(repo)

    with pytest.raises(OrchestrationServiceError):
        service.retry_task(
            str(TASK_ID),
            failure_category="timeout",
            attempt_number=1,
        )


def test_retry_attempt_history_read_failure_is_wrapped():
    repo = FakeTaskRepository(attempts=[make_attempt()])
    repo.attempts_error = RuntimeError("synthetic read failure")
    service, _ = make_service(repo)

    with pytest.raises(OrchestrationServiceError):
        service.retry_task(
            str(TASK_ID),
            failure_category="timeout",
            attempt_number=1,
        )

    assert repo.scheduled == []


def test_resume_delegates_to_control_service():
    class Controls:
        def __init__(self):
            self.calls = []

        def resume(self, task_id, *, resumed_by):
            self.calls.append((task_id, resumed_by))
            return TaskStatus.EXECUTING

    controls = Controls()
    service, _ = make_service(controls=controls)

    result = service.resume_task(str(TASK_ID), resumed_by="operator")

    assert result == TaskStatus.EXECUTING
    assert controls.calls == [(str(TASK_ID), "operator")]


def test_resume_requires_control_service():
    service, _ = make_service()

    with pytest.raises(OrchestrationServiceError):
        service.resume_task(str(TASK_ID))


def test_resume_control_failure_is_wrapped():
    class Controls:
        def resume(self, task_id, *, resumed_by):
            raise RuntimeError("synthetic resume failure")

    service, _ = make_service(controls=Controls())

    with pytest.raises(OrchestrationServiceError):
        service.resume_task(str(TASK_ID))


def test_escalation_persists_recommendation_without_acting():
    service, repo = make_service()

    decision = service.evaluate_escalation(
        failure_category="invalid-output",
        task_id=str(TASK_ID),
        actor="test-worker",
    )

    assert decision.required is True
    assert len(repo.events) == 1

    event = repo.events[0][1]
    assert event["event_type"] == "orchestration.escalation_decision"
    payload = event["payload"]
    assert payload["required"] is True
    assert payload["action_taken"] == "none"
    assert payload["cloud_handoff_started"] is False
    assert payload["task_state_changed"] is False
    assert event["actor"] == "test-worker"


def test_escalation_without_task_id_remains_policy_only():
    service, repo = make_service()

    decision = service.evaluate_escalation(
        failure_category="invalid-output"
    )

    assert decision.required is True
    assert repo.events == []


def test_escalation_event_write_failure_is_wrapped():
    repo = FakeTaskRepository()
    repo.event_error = RuntimeError("synthetic event failure")
    service, _ = make_service(repo)

    with pytest.raises(OrchestrationServiceError):
        service.evaluate_escalation(
            failure_category="invalid-output",
            task_id=str(TASK_ID),
        )


@pytest.mark.parametrize("score", [True, -0.1, 1.1, float("nan")])
def test_escalation_rejects_invalid_persisted_quality_score(score):
    service, repo = make_service()

    with pytest.raises(ValueError):
        service.evaluate_escalation(
            quality_score=score,
            task_id=str(TASK_ID),
        )

    assert repo.events == []


def test_escalation_rejects_invalid_actor():
    service, repo = make_service()

    with pytest.raises(ValueError):
        service.evaluate_escalation(
            failure_category="invalid-output",
            task_id=str(TASK_ID),
            actor="bad\nactor",
        )

    assert repo.events == []


def test_worker_service_wrapper_requires_coordinator():
    service, _ = make_service()

    with pytest.raises(OrchestrationServiceError):
        service.claim_next_task(worker_id="test-worker")


def test_worker_service_wrapper_propagates_claim_failure_safely():
    class Workers:
        def claim_ready_task(self, worker_id, *, lease_seconds):
            raise RuntimeError("synthetic claim failure")

    service, _ = make_service(workers=Workers())

    with pytest.raises(OrchestrationServiceError):
        service.claim_next_task(worker_id="test-worker")


def test_worker_service_wrapper_propagates_heartbeat_failure_safely():
    class Workers:
        def heartbeat(self, lease, *, lease_seconds):
            raise RuntimeError("synthetic heartbeat failure")

    service, _ = make_service(workers=Workers())

    with pytest.raises(OrchestrationServiceError):
        service.heartbeat(object())


def test_worker_service_wrapper_propagates_finalization_failure_safely():
    class Workers:
        def finalize_execution(self, lease, attempt_id, *, actor):
            raise RuntimeError("synthetic finalization failure")

    service, _ = make_service(workers=Workers())

    with pytest.raises(OrchestrationServiceError):
        service.finalize_execution(
            object(), str(ATTEMPT_ID)
        )


class FakePreparationRepository:
    def __init__(self):
        self.task = SimpleNamespace(
            id=TASK_ID,
            status=TaskStatus.PLANNING,
            version=4,
        )
        self.prepared = []

    def get_task(self, task_id):
        assert str(task_id) == str(TASK_ID)
        return self.task

    def prepare_execution(self, attempt, *, expected_version, actor):
        self.prepared.append((attempt, expected_version, actor))
        self.task.status = TaskStatus.READY
        self.task.version += 1
        return attempt


def make_execution_plan():
    role = RoleAssignment(
        role_id="implementation",
        matched_capabilities=("coding",),
        score=100.0,
        rationale="coding capability matched",
    )
    candidate = RoutingCandidate(
        harness_id="codex",
        model_id="default",
        capabilities=frozenset({"coding"}),
    )
    route = RouteDecision(
        selected=candidate,
        score=0.9,
        considered_count=1,
        rejected={},
        rationale="eligible local route",
    )
    escalation = EscalationDecision(
        required=False,
        reason=None,
        prefer_cloud=True,
        recommended_action="continue",
    )
    return ExecutionPlan(
        role=role,
        route=route,
        escalation=escalation,
        created_at=NOW,
    )


def test_prepare_execution_persists_selected_attempt_and_returns_ready_task():
    repo = FakePreparationRepository()
    service = OrchestrationService(task_repository=repo)

    result = service.prepare_execution(
        str(TASK_ID),
        make_execution_plan(),
        expected_version=4,
    )

    assert result.task.status == TaskStatus.READY
    assert result.task.version == 5
    assert len(repo.prepared) == 1
    attempt, expected_version, actor = repo.prepared[0]
    assert attempt.task_id == str(TASK_ID)
    assert attempt.status.value == "queued"
    assert attempt.role_id == "implementation"
    assert attempt.harness_id == "codex"
    assert attempt.model_id == "default"
    assert expected_version == 4
    assert actor == "orchestrator"


def test_prepare_execution_refuses_escalation_required_plan():
    repo = FakePreparationRepository()
    service = OrchestrationService(task_repository=repo)
    plan = make_execution_plan()
    plan = ExecutionPlan(
        role=plan.role,
        route=plan.route,
        escalation=EscalationDecision(
            required=True,
            reason="policy requires escalation",
            prefer_cloud=True,
            recommended_action="escalate",
        ),
        created_at=NOW,
    )

    with pytest.raises(OrchestrationServiceError, match="escalation-required"):
        service.prepare_execution(
            str(TASK_ID), plan, expected_version=4
        )

    assert repo.prepared == []
