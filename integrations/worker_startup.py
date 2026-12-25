"""Bounded, read-only confirmation that a scheduled worker became ready."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Callable

from integrations.worker_status import WorkerStatusError, WorkerStatusStore


@dataclass(frozen=True, slots=True)
class WorkerStartWaitResult:
    """Outcome of observing worker startup after a scheduler start request."""

    status: str
    elapsed_seconds: float
    last_state: str


def wait_for_worker_ready(
    worker_id: str,
    *,
    timeout_seconds: float = 60.0,
    poll_interval_seconds: float = 0.5,
    read_status: Callable[[str], dict[str, Any] | None] | None = None,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> WorkerStartWaitResult:
    """Wait for a fresh, live, ready worker snapshot; never starts/stops a process."""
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
    last_state = "missing"
    while True:
        try:
            record = reader(worker_id)
        except WorkerStatusError:
            return WorkerStartWaitResult(
                "invalid_status", max(0.0, monotonic() - started), last_state,
            )
        if record is not None:
            service = record.get("service")
            if not isinstance(service, dict):
                return WorkerStartWaitResult(
                    "invalid_status", max(0.0, monotonic() - started), "unknown",
                )
            last_state = str(service.get("state", "unknown"))
            if last_state == "failed":
                return WorkerStartWaitResult(
                    "failed", max(0.0, monotonic() - started), last_state,
                )
            # A dead PID with a non-terminal snapshot can belong to the
            # previous worker instance. Task Scheduler launches asynchronously;
            # allow the replacement to publish its new PID/status before
            # classifying startup as failed. A dead, terminal snapshot is final.
            if last_state == "stopped" and record.get("process_alive") is False:
                return WorkerStartWaitResult(
                    "process_exited", max(0.0, monotonic() - started), last_state,
                )
            if (
                record.get("process_alive") is True
                and record.get("heartbeat_stale") is True
            ):
                return WorkerStartWaitResult(
                    "stale", max(0.0, monotonic() - started), last_state,
                )
            if (
                record.get("process_alive") is True
                and record.get("heartbeat_stale") is False
                and last_state == "running"
                and service.get("ready") is True
            ):
                return WorkerStartWaitResult(
                    "ready", max(0.0, monotonic() - started), last_state,
                )
        now = monotonic()
        if now >= deadline:
            return WorkerStartWaitResult(
                "timed_out", max(0.0, now - started), last_state,
            )
        sleep(min(float(poll_interval_seconds), max(0.0, deadline - now)))
