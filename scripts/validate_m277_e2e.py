
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID, uuid4
import json
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.application import create_application
from core.orchestrator.models import (
    AttemptStatus,
    ExecutionAttempt,
    TaskRecord,
    TaskRequest,
    TaskStatus,
)
from core.orchestrator.planning import RoleDefinition, RoutingCandidate
from core.orchestrator.workers import WorkerLease
from integrations.contracts import HarnessExecutionRequest
from integrations.worker import HarnessWorker


WORKER_ID = "m277-validation-worker"
POLL_INTERVAL = 2
MAX_WAIT_SECONDS = 600
ACTOR = "m277-validation"


def create_runtime():
    return create_application(
        database_bootstrap_config_root=ROOT / "config",
        auto_activate_integrations=False,
    )


def transition_task(repository, task_id, target, reason):
    current = repository.get_task(task_id)
    return repository.transition(
        task_id,
        expected_version=current.version,
        target=target,
        reason=reason,
        actor=ACTOR,
    )


def claim_validation_task(app, task_id):
    """Create a lease only for this validation task."""
    workers = app.worker_coordinator
    tasks = workers._table("frank_tasks")
    events = workers._table("frank_task_events")
    leases = workers._table("frank_worker_leases")
    token = uuid4()
    lease_seconds = 600

    with workers.database.connect(purpose="worker.claim") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT id
                FROM {tasks}
                WHERE id = %s
                  AND status = %s
                  AND (available_at IS NULL OR available_at <= CURRENT_TIMESTAMP)
                FOR UPDATE
                """,
                (task_id, TaskStatus.READY.value),
            )
            if cursor.fetchone() is None:
                raise RuntimeError("Validation task is not READY or available.")

            cursor.execute(
                f"""
                INSERT INTO {leases} (
                    task_id, worker_id, lease_token,
                    leased_at, heartbeat_at, expires_at
                ) VALUES (
                    %s, %s, %s, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
                    CURRENT_TIMESTAMP + (%s * INTERVAL '1 second')
                )
                RETURNING leased_at, heartbeat_at, expires_at
                """,
                (task_id, WORKER_ID, str(token), lease_seconds),
            )
            lease_row = cursor.fetchone()

            cursor.execute(
                f"""
                UPDATE {tasks}
                SET status = %s,
                    available_at = NULL,
                    version = version + 1,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s AND status = %s
                RETURNING version
                """,
                (
                    TaskStatus.EXECUTING.value,
                    task_id,
                    TaskStatus.READY.value,
                ),
            )
            if cursor.fetchone() is None:
                raise RuntimeError("Validation task claim failed.")

            cursor.execute(
                f"""
                SELECT COALESCE(MAX(sequence), 0) + 1
                FROM {events}
                WHERE task_id = %s
                """,
                (task_id,),
            )
            sequence = cursor.fetchone()[0]

            cursor.execute(
                f"""
                INSERT INTO {events} (
                    id, task_id, sequence, event_type, actor,
                    from_status, to_status, payload, occurred_at
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s::jsonb,
                    CURRENT_TIMESTAMP
                )
                """,
                (
                    str(uuid4()),
                    task_id,
                    sequence,
                    "worker.task_claimed",
                    WORKER_ID,
                    TaskStatus.READY.value,
                    TaskStatus.EXECUTING.value,
                    json.dumps({"lease_created": True, "validation": "M27.7"}),
                ),
            )

    return WorkerLease(
        task_id=UUID(task_id),
        worker_id=WORKER_ID,
        token=token,
        leased_at=lease_row[0],
        heartbeat_at=lease_row[1],
        expires_at=lease_row[2],
    )


def normalize_status(value):
    value = getattr(value, "value", value)
    return value.strip().lower() if isinstance(value, str) else ""


def main():
    marker = f"FRANKENSTEIN_M277_{uuid4().hex[:12].upper()}"
    started = datetime.now(timezone.utc)
    runtime = create_runtime()
    restarted = None

    try:
        task_request = TaskRequest(
            request=(
                f"Return exactly this validation marker on its own line: {marker}\n"
                "Do not modify files, execute commands, or perform other work."
            ),
            intended_outcome="Verify real Codex execution and task finalization.",
            explicit_requirements=(
                "Use the Codex harness.",
                "Do not modify the workspace.",
            ),
            acceptance_criteria=(
                f"Output contains the exact marker {marker}.",
            ),
            user_constraints=("Read-only execution.",),
        )

        task = runtime.task_repository.create_task(
            TaskRecord(request=task_request),
            actor=ACTOR,
        )
        task_id = str(task.id)
        print(f"Task created: {task_id}")

        transition_task(
            runtime.task_repository,
            task_id,
            TaskStatus.VALIDATING,
            "M27.7 validation",
        )
        transition_task(
            runtime.task_repository,
            task_id,
            TaskStatus.PLANNING,
            "Prepare execution plan",
        )

        plan = runtime.orchestration.plan_task(
            roles=[
                RoleDefinition(
                    id="m277-validation",
                    description="Read-only end-to-end validation",
                )
            ],
            candidates=[
                RoutingCandidate(
                    harness_id="codex",
                    model_id="codex-managed-default",
                    available=True,
                    local=False,
                    quality_score=1.0,
                    latency_seconds=60,
                    estimated_cost=0,
                    metadata={"validation": "M27.7"},
                )
            ],
            task_id=task_id,
        )

        if plan.role is None or plan.route.selected is None:
            raise RuntimeError("Planner did not select a role and execution route.")

        selected = plan.route.selected
        if selected.harness_id != "codex":
            raise RuntimeError(
                f"Planner selected unexpected harness: {selected.harness_id}"
            )

        role_id = plan.role.role_id
        harness_id = selected.harness_id

        transition_task(
            runtime.task_repository,
            task_id,
            TaskStatus.READY,
            "Validated Codex execution plan",
        )

        attempt = ExecutionAttempt(
            task_id=task_id,
            role_id=role_id,
            harness_id=harness_id,
            metadata={
                "validation": "m277",
                "plan_version": plan.plan_version,
                "planned_model_id": selected.model_id,
            },
        )
        runtime.task_repository.create_attempt(attempt)
        attempt_id = str(attempt.id)
        print(f"Attempt created: {attempt_id}")
        print(f"Plan selected: {harness_id} / {selected.model_id}")

        lease = claim_validation_task(runtime, task_id)

        def request_factory(persisted_task, persisted_attempt):
            return HarnessExecutionRequest(
                task_id=str(persisted_task.id),
                attempt_id=str(persisted_attempt.id),
                role_id=persisted_attempt.role_id or role_id,
                prompt=persisted_task.request.request,
                constraints=("Read-only execution.",),
                metadata={
                    "harness_id": harness_id,
                    "cwd": str(ROOT),
                    "sandbox_mode": "read-only",
                },
            )

        worker = HarnessWorker(
            orchestration=runtime.orchestration,
            repository=runtime.task_repository,
            worker_coordinator=runtime.worker_coordinator,
            execution_coordinator=runtime.harness_execution_coordinator,
            request_factory=request_factory,
            worker_id=WORKER_ID,
            lease_seconds=600,
        )

        # Supply the isolated task lease to the normal worker dispatch path.
        worker._orchestration.claim_next_task = lambda **kwargs: lease

        session = worker.claim_and_dispatch()
        if session is None:
            raise RuntimeError("Worker did not dispatch the validation task.")

        execution_id = session.execution_id
        print(f"Codex execution started: {execution_id}")

        deadline = time.monotonic() + MAX_WAIT_SECONDS
        result = None
        status = ""

        while time.monotonic() < deadline:
            session, result = worker.poll(session)
            status = normalize_status(getattr(result, "status", None))

            if status in {
                "succeeded", "success", "completed",
                "failed", "error", "cancelled", "canceled", "interrupted",
            }:
                break

            time.sleep(POLL_INTERVAL)
        else:
            raise TimeoutError(
                "Codex execution exceeded the validation timeout. "
                "The task and lease may require reconciliation."
            )

        output = str(getattr(result, "output", "") or "")

        if status not in {"succeeded", "success", "completed"}:
            raise RuntimeError(f"Codex execution ended with status: {status}")

        if marker not in output:
            raise RuntimeError("Codex output did not contain the validation marker.")

        persisted_task = runtime.task_repository.get_task(task_id)
        attempts = runtime.task_repository.get_attempts(task_id)
        persisted_attempt = next(
            item for item in attempts if str(item.id) == attempt_id
        )

        if persisted_task.status != TaskStatus.COMPLETED:
            raise RuntimeError(
                f"Task was not completed: {persisted_task.status.value}"
            )

        if persisted_attempt.status != AttemptStatus.SUCCEEDED:
            raise RuntimeError(
                f"Attempt was not successful: {persisted_attempt.status.value}"
            )

        runtime.close()
        runtime = None

        restarted = create_runtime()
        final_task = restarted.task_repository.get_task(task_id)
        final_attempt = next(
            item
            for item in restarted.task_repository.get_attempts(task_id)
            if str(item.id) == attempt_id
        )

        if final_task.status != TaskStatus.COMPLETED:
            raise RuntimeError("Restart persistence check failed for task.")

        if final_attempt.status != AttemptStatus.SUCCEEDED:
            raise RuntimeError("Restart persistence check failed for attempt.")

        finished = datetime.now(timezone.utc)
        report = {
            "validation": "M27.7",
            "result": "passed",
            "marker": marker,
            "marker_verified": True,
            "task_id": task_id,
            "attempt_id": attempt_id,
            "execution_id": execution_id,
            "task_status": final_task.status.value,
            "attempt_status": final_attempt.status.value,
            "harness": harness_id,
            "planned_model_id": selected.model_id,
            "plan_version": plan.plan_version,
            "started_at": started.isoformat(),
            "finished_at": finished.isoformat(),
            "duration_seconds": round((finished - started).total_seconds(), 2),
            "restart_persistence_verified": True,
            "native_exit_code": (getattr(result, "metadata", None) or {}).get(
                "native_exit_code", "unknown"
            ),
        }

        artifacts = ROOT / "artifacts"
        artifacts.mkdir(parents=True, exist_ok=True)
        report_path = artifacts / f"m277_e2e_{finished:%Y%m%dT%H%M%SZ}.json"
        report_path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        print("\nM27.7 PASSED")
        print(json.dumps(report, indent=2, ensure_ascii=False))
        print(f"Evidence: {report_path}")

    finally:
        if restarted is not None:
            restarted.close()
        if runtime is not None:
            runtime.close()


if __name__ == "__main__":
    main()
