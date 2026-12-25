"""Bounded, read-only confirmation of graceful worker shutdown."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Callable

from integrations.worker_status import WorkerStatusError, WorkerStatusStore


@dataclass(frozen=True, slots=True)
class WorkerStopWaitResult:
    """Outcome of observing a worker after a graceful-stop request."""

    status: str
    elapsed_seconds: float
    last_state: str


def wait_for_worker_stop(
    worker_id: str,
    *,
    timeout_seconds: float = 60.0,
    poll_interval_seconds: float = 0.5,
    read_status: Callable[[str], dict[str, Any] | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> WorkerStopWaitResult:
    """Wait for explicit stopped state and process exit; never signals/kills it.

    A missing record, stale heartbeat, failed service, or process exit without
    a clean stopped snapshot is not treated as successful shutdown.
    """
    for name, value in (
        ("timeout_seconds", timeout_seconds),
        ("poll_interval_seconds", poll_interval_seconds),
    ):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or value <= 0
        ):
            raise ValueError(f"{name} must be positive and finite")
    if not isinstance(worker_id, str) or not worker_id.strip():
        raise ValueError("worker_id must be non-empty")
    if not callable(sleep) or not callable(monotonic):
        raise TypeError("sleep and monotonic must be callable")

    reader = read_status or WorkerStatusStore.read
    if not callable(reader):
        raise TypeError("read_status must be callable")

    started = monotonic()
    deadline = started + float(timeout_seconds)
    last_state = "unknown"
    while True:
        try:
            record = reader(worker_id)
        except WorkerStatusError:
            return WorkerStopWaitResult(
                "invalid_status", max(0.0, monotonic() - started), "unknown",
            )
        if record is None:
            return WorkerStopWaitResult(
                "missing_status", max(0.0, monotonic() - started), "unknown",
            )
        service = record.get("service")
        if not isinstance(service, dict):
            return WorkerStopWaitResult(
                "invalid_status", max(0.0, monotonic() - started), "unknown",
            )
        last_state = str(service.get("state", "unknown"))
        alive = record.get("process_alive")
        if last_state == "stopped" and alive is False and service.get("can_exit") is True:
            return WorkerStopWaitResult(
                "stopped", max(0.0, monotonic() - started), last_state,
            )
        if last_state == "failed":
            return WorkerStopWaitResult(
                "failed", max(0.0, monotonic() - started), last_state,
            )
        # A stopped service snapshot is not proof that its host process has
        # exited. Keep observing that exact generation until exit or timeout.
        if last_state == "stopped" and alive is True and record.get("heartbeat_stale") is True:
            return WorkerStopWaitResult(
                "stale", max(0.0, monotonic() - started), last_state,
            )
        if alive is False:
            return WorkerStopWaitResult(
                "process_exited_uncleanly",
                max(0.0, monotonic() - started),
                last_state,
            )
        if record.get("heartbeat_stale") is True:
            return WorkerStopWaitResult(
                "stale", max(0.0, monotonic() - started), last_state,
            )
        now = monotonic()
        if now >= deadline:
            return WorkerStopWaitResult(
                "timed_out", max(0.0, now - started), last_state,
            )
        sleep(min(float(poll_interval_seconds), max(0.0, deadline - now)))
