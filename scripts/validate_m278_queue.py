
from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.application import create_application
from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.migrations import apply_migrations
from core.orchestrator.models import (
    AttemptStatus,
    ExecutionAttempt,
    TaskRecord,
    TaskRequest,
    TaskStatus,
)
from core.orchestrator.repositories import PostgresTaskRepository
from core.orchestrator.service import OrchestrationService
from core.orchestrator.workers import WorkerCoordinator


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def make_ready(repo, label):
    task = repo.create_task(
        TaskRecord(
            request=TaskRequest(
                request=f"M27.8 validation: {label}",
                intended_outcome="Validate PostgreSQL orchestration.",
                acceptance_criteria=("No harness dispatch.",),
                user_constraints=("Isolated schema.",),
            )
        ),
        actor="m278-validation",
    )

    for target in (
        TaskStatus.VALIDATING,
        TaskStatus.PLANNING,
        TaskStatus.READY,
    ):
        current = repo.get_task(task.id)
        repo.transition(
            task.id,
            expected_version=current.version,
            target=target,
            reason="M27.8 validation",
            actor="m278-validation",
        )

    return repo.get_task(task.id)


def add_attempt(repo, task):
    return repo.create_attempt(
        ExecutionAttempt(
            task_id=task.id,
            status=AttemptStatus.QUEUED,
            role_id="m278-validation",
            harness_id="validation-only",
            metadata={"validation": "m278"},
        )
    )


def update_attempt(repo, attempt, target, failure_category=None):
    current = next(
        item for item in repo.get_attempts(attempt.task_id)
        if str(item.id) == str(attempt.id)
    )

    updated = replace(
        current,
        status=target,
        failure_category=failure_category,
        started_at=current.started_at or datetime.now(timezone.utc),
        finished_at=(
            datetime.now(timezone.utc)
            if target in {
                AttemptStatus.SUCCEEDED,
                AttemptStatus.FAILED,
            }
            else None
        ),
    )

    return repo.update_attempt(
        updated,
        expected_status=current.status,
        actor="m278-validation",
    )


def events_for(database, task_id):
    schema = '"' + database.settings.schema + '"'
    with database.connect(purpose="worker.claim") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT sequence, event_type
                FROM {schema}.frank_task_events
                WHERE task_id = %s
                ORDER BY sequence
                """,
                (str(task_id),),
            )
            return cursor.fetchall()


def lease_count(database, task_id):
    schema = '"' + database.settings.schema + '"'
    with database.connect(purpose="worker.claim") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT COUNT(*)
                FROM {schema}.frank_worker_leases
                WHERE task_id = %s
                """,
                (str(task_id),),
            )
            return cursor.fetchone()[0]


def complete_task(database, repo, service, lease, attempt):
    update_attempt(repo, attempt, AttemptStatus.RUNNING)
    update_attempt(repo, attempt, AttemptStatus.SUCCEEDED)

    result = service.finalize_execution(
        lease,
        str(attempt.id),
        actor="m278-validation",
    )

    task = repo.get_task(str(lease.task_id))
    attempts = repo.get_attempts(str(lease.task_id))
    matching = [
        item for item in attempts
        if str(item.id) == str(attempt.id)
    ]

    require(result == TaskStatus.COMPLETED, "Wrong finalization result.")
    require(task.status == TaskStatus.COMPLETED, "Task not completed.")
    require(len(matching) == 1, "Attempt missing after finalization.")
    require(
        matching[0].status == AttemptStatus.SUCCEEDED,
        "Attempt status inconsistent.",
    )
    require(
        lease_count(database, lease.task_id) == 0,
        "Finalized task still has a lease.",
    )


def main():
    runtime = create_application(
        database_bootstrap_config_root=ROOT / "config",
        auto_activate_integrations=False,
    )

    evidence = {
        "validation": "M27.8",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "checks": {},
    }

    try:
        base = runtime.database_runtime
        require(base is not None, "PostgreSQL runtime unavailable.")

        schema = "m278_" + uuid4().hex[:20]
        evidence["schema"] = schema

        database = DatabaseRuntime(
            settings=replace(base.settings, schema=schema),
            connection_factory=base.connection_factory,
        )

        print(f"Isolated schema: {schema}")
        apply_migrations(database)

        repo = PostgresTaskRepository(database)
        workers = WorkerCoordinator(database)
        service = OrchestrationService(
            task_repository=repo,
            worker_coordinator=workers,
        )

        # FIFO ordering and terminal finalization.
        task_a = make_ready(repo, "FIFO A")
        attempt_a = add_attempt(repo, task_a)
        task_b = make_ready(repo, "FIFO B")
        attempt_b = add_attempt(repo, task_b)

        lease_a = service.claim_next_task(
            worker_id="m278-fifo-a", lease_seconds=300
        )
        lease_b = service.claim_next_task(
            worker_id="m278-fifo-b", lease_seconds=300
        )

        require(lease_a is not None, "First FIFO claim failed.")
        require(lease_b is not None, "Second FIFO claim failed.")
        require(
            str(lease_a.task_id) == task_a.id
            and str(lease_b.task_id) == task_b.id,
            "FIFO ordering failed.",
        )

        complete_task(database, repo, service, lease_a, attempt_a)
        complete_task(database, repo, service, lease_b, attempt_b)

        evidence["checks"]["fifo_finalization"] = {"passed": True}
        print("PASS: FIFO and terminal finalization")

        # Concurrent claims.
        concurrent_tasks = [
            make_ready(repo, "concurrent A"),
            make_ready(repo, "concurrent B"),
        ]
        concurrent_attempts = {
            task.id: add_attempt(repo, task)
            for task in concurrent_tasks
        }

        def claim(worker_id):
            return service.claim_next_task(
                worker_id=worker_id,
                lease_seconds=300,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [
                pool.submit(claim, "m278-concurrent-a"),
                pool.submit(claim, "m278-concurrent-b"),
            ]
            leases = [future.result() for future in futures]

        require(all(leases), "Concurrent claim failed.")
        claimed = [str(lease.task_id) for lease in leases]
        require(
            len(set(claimed)) == 2
            and set(claimed) == {task.id for task in concurrent_tasks},
            "Concurrent claims were not distinct.",
        )

        evidence["checks"]["concurrent_claims"] = {"passed": True}
        print("PASS: concurrent claims are distinct")

        # Escalation recommendation.
        escalation = service.evaluate_escalation(
            failure_category="invalid-output",
            task_id=claimed[0],
            actor="m278-validation",
        )
        require(escalation.required, "Expected escalation recommendation.")
        require(
            repo.get_task(claimed[0]).status == TaskStatus.EXECUTING,
            "Escalation changed task state.",
        )
        require(
            any(
                event[1] == "orchestration.escalation_decision"
                for event in events_for(database, claimed[0])
            ),
            "Escalation event missing.",
        )

        evidence["checks"]["escalation"] = {"passed": True}
        print("PASS: escalation persisted without state change")

        for lease in leases:
            attempt = concurrent_attempts[str(lease.task_id)]
            complete_task(database, repo, service, lease, attempt)

        evidence["checks"]["concurrent_finalization"] = {"passed": True}
        print("PASS: concurrent task finalization")

        # Retry scheduling from a persisted failed attempt.
        retry_task = make_ready(repo, "retry scheduling")
        retry_attempt = add_attempt(repo, retry_task)
        retry_lease = service.claim_next_task(
            worker_id="m278-retry-worker",
            lease_seconds=300,
        )
        require(
            retry_lease is not None
            and str(retry_lease.task_id) == retry_task.id,
            "Retry task claim failed.",
        )

        update_attempt(repo, retry_attempt, AttemptStatus.RUNNING)
        update_attempt(
            repo,
            retry_attempt,
            AttemptStatus.FAILED,
            failure_category="timeout",
        )
        service.finalize_execution(
            retry_lease,
            str(retry_attempt.id),
            actor="m278-validation",
        )

        require(
            repo.get_task(retry_task.id).status == TaskStatus.FAILED,
            "Failed attempt did not finalize task as FAILED.",
        )

        retry = service.retry_task(
            retry_task.id,
            failure_category="timeout",
            attempt_number=1,
            actor="m278-validation",
        )
        require(retry.decision.allowed, "Retry policy denied timeout.")
        require(
            repo.get_task(retry_task.id).status == TaskStatus.READY,
            "Retry did not schedule task.",
        )

        evidence["checks"]["retry"] = {"passed": True}
        print("PASS: retry scheduling")

        # Expired lease and rejection of unsupported recovery.
        recovery_task = make_ready(repo, "expired lease recovery")
        add_attempt(repo, recovery_task)
        recovery_lease = service.claim_next_task(
            worker_id="m278-expiry-worker",
            lease_seconds=300,
        )
        require(
            recovery_lease is not None
            and str(recovery_lease.task_id) == recovery_task.id,
            "Recovery fixture claim failed.",
        )

        schema_sql = '"' + schema + '"'
        with database.connect(purpose="worker.recovery") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    UPDATE {schema_sql}.frank_worker_leases
                    SET expires_at = CURRENT_TIMESTAMP - INTERVAL '1 minute'
                    WHERE task_id = %s
                    """,
                    (recovery_task.id,),
                )
                require(cursor.rowcount == 1, "Lease expiry failed.")

        workers.recover_expired_leases(limit=50)
        recovered = service.claim_recoverable_task(
            worker_id="m278-recovery-worker",
            task_id=recovery_task.id,
            lease_seconds=300,
        )

        require(recovered is None, "Unsafe recovery was accepted.")
        require(
            repo.get_task(recovery_task.id).status == TaskStatus.EXECUTING,
            "Expired execution became redispatchable.",
        )

        evidence["checks"]["expired_lease_safety"] = {"passed": True}
        print("PASS: unsafe recovery rejected")

        # Event sequence integrity.
        all_tasks = [
            task_a, task_b,
            *concurrent_tasks,
            retry_task, recovery_task,
        ]

        for task in all_tasks:
            rows = events_for(database, task.id)
            sequences = [row[0] for row in rows]
            require(
                sequences == list(range(1, len(sequences) + 1)),
                f"Event sequence gap: {task.id}",
            )

        evidence["checks"]["event_history"] = {
            "passed": True,
            "task_count": len(all_tasks),
        }
        evidence["result"] = "passed"
        print("PASS: event history integrity")

    except Exception as exc:
        evidence["result"] = "failed"
        evidence["error"] = f"{type(exc).__name__}: {exc}"
        raise

    finally:
        evidence["finished_at"] = datetime.now(timezone.utc).isoformat()
        artifacts = ROOT / "artifacts"
        artifacts.mkdir(exist_ok=True)
        output = artifacts / (
            "m278_queue_corrected_"
            + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            + ".json"
        )
        output.write_text(
            json.dumps(evidence, indent=2, default=str) + "\n",
            encoding="utf-8",
        )
        print(f"Evidence: {output}")
        if "schema" in evidence:
            print(f"Validation schema retained: {evidence['schema']}")
        runtime.close()


if __name__ == "__main__":
    main()
