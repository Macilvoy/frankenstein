
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

from core.orchestrator.models import AttemptStatus, ExecutionAttempt
from integrations.contracts import HarnessExecutionRequest
from integrations.execution import HarnessExecutionCoordinator
from integrations.registry import build_default_harness_registry


class MemoryAttemptRepository:
    def __init__(self, attempt):
        self.attempt = attempt

    def get_attempts(self, task_id):
        return [self.attempt] if self.attempt.task_id == task_id else []

    def update_attempt(self, attempt, *, expected_status, actor):
        if self.attempt.status != expected_status:
            raise RuntimeError(
                f"Repository status mismatch: {self.attempt.status!r} "
                f"!= {expected_status!r}"
            )
        self.attempt = attempt


def norm(value):
    return str(getattr(value, "value", value)).lower().split(".")[-1]


def run_adapter(registry, harness_id):
    adapter = registry.get_adapter(harness_id)
    timeout_seconds = int(
        os.environ.get("FRANKENSTEIN_ADAPTER_TIMEOUT_SECONDS", "180")
    )
    if not 30 <= timeout_seconds <= 900:
        raise ValueError(
            "FRANKENSTEIN_ADAPTER_TIMEOUT_SECONDS must be between 30 and 900"
        )

    task_id = f"diag-{uuid.uuid4().hex[:10]}"
    attempt_id = f"attempt-{uuid.uuid4().hex[:10]}"
    marker = f"{harness_id.upper()}_COORDINATOR_OK"

    attempt = ExecutionAttempt(
        task_id=task_id,
        id=attempt_id,
        status=AttemptStatus.QUEUED,
        harness_id=harness_id,
        metadata={},
    )
    repository = MemoryAttemptRepository(attempt)

    coordinator = HarnessExecutionCoordinator(
        repository=repository,
        registry=registry,
    )

    request = HarnessExecutionRequest(
        task_id=task_id,
        attempt_id=attempt_id,
        role_id="coordinator-diagnostic",
        prompt=(
            "Do not use tools or execute commands. "
            f"Reply with exactly: {marker}"
        ),
        metadata={"harness_id": harness_id, "cwd": str(Path.cwd())},
    )

    print(f"\nStarting {harness_id}...", flush=True)

    started = coordinator.start(request, actor="diagnostic")
    record = adapter._executions[started.execution_id]

    print(f"Execution: {started.execution_id}", flush=True)
    print(f"PID: {record.process.pid}", flush=True)
    print(f"Log: {record.output_path}", flush=True)

    result = None
    timed_out = False
    started_monotonic = time.monotonic()
    for second in range(1, timeout_seconds + 1):
        time.sleep(1)

        result = coordinator.poll(
            task_id, attempt_id, actor="diagnostic"
        )

        exit_code = record.process.poll()
        result_status = norm(result.status)
        attempt_status = norm(repository.attempt.status)

        elapsed = int(time.monotonic() - started_monotonic)
        print(
            f"{elapsed:03}s | "
            f"process_exit={exit_code} | "
            f"result={result_status} | "
            f"attempt={attempt_status} | "
            f"output={str(result.output or '')[-160:]!r}",
            flush=True,
        )

        if result_status in {
            "succeeded", "success", "completed",
            "failed", "error", "interrupted",
            "cancelled", "canceled",
        }:
            break

    else:
        timed_out = True
        print(
            f"TIMEOUT after {timeout_seconds}s: cancelling execution.",
            flush=True,
        )
        coordinator.cancel(task_id, attempt_id)
        # Cancellation is adapter-side; poll once more so the coordinator
        # persists the native terminal state in the diagnostic repository.
        result = coordinator.poll(
            task_id, attempt_id, actor="diagnostic"
        )

    return {
        "harness": harness_id,
        "execution_id": started.execution_id,
        "process_exit": record.process.poll(),
        "result_status": norm(result.status) if result else None,
        "attempt_status": norm(repository.attempt.status),
        "output": str(result.output or "") if result else "",
        "log_path": str(record.output_path),
        "marker_found": bool(result and marker in (result.output or "")),
        "timed_out": timed_out,
        "timeout_seconds": timeout_seconds,
    }


def main():
    registry = build_default_harness_registry()
    results = []

    for harness_id in ("hermes", "omp"):
        try:
            result = run_adapter(registry, harness_id)
        except Exception as exc:
            result = {
                "harness": harness_id,
                "error": f"{type(exc).__name__}: {exc}",
            }

        results.append(result)
        print(json.dumps(result, indent=2), flush=True)

    Path("artifacts").mkdir(exist_ok=True)
    report = Path("artifacts") / "coordinator_diagnostic.json"
    report.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nReport: {report}", flush=True)


if __name__ == "__main__":
    main()
