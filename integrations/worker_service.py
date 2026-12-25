"""Independently hosted worker lifecycle with optional idle auto-shutdown.

A CLI, service manager or container can own this loop without owning the
lifetime of submitted tasks. Native harness execution remains inside adapters.
An idle timeout supports on-demand CLI use; omitting it preserves persistent
service-manager operation.
"""
from __future__ import annotations

import math
import threading
from datetime import datetime, timezone
import time
from typing import Any, Callable

from .worker import HarnessWorkerError


class WorkerServiceError(RuntimeError):
    """Worker service lifecycle or supervision failure."""


class WorkerService:
    """Supervise a HarnessWorker with bounded recovery and graceful shutdown.

    run_once is deterministic and suitable for service managers and tests.
    run_forever supplies the process loop. Failures are retried with bounded
    exponential backoff; exhausted retries leave leases and native executions
    for normal lease-expiry recovery.
    """

    def __init__(
        self,
        worker: Any,
        *,
        poll_interval_seconds: float = 1.0,
        max_active_executions: int = 1,
        max_recoveries_per_cycle: int = 2,
        max_consecutive_failures: int = 5,
        maximum_backoff_seconds: float = 30.0,
        idle_timeout_seconds: float | None = None,
        startup_recovery: Callable[[], Any] | None = None,
        recover_before_ready: bool = False,
    ) -> None:
        if worker is None:
            raise ValueError("worker is required")
        if startup_recovery is not None and not callable(startup_recovery):
            raise TypeError("startup_recovery must be callable when supplied")
        for name in (
            "claim_and_dispatch", "recover_next_execution", "poll",
            "request_shutdown", "shutdown_snapshot", "health_snapshot",
        ):
            if not callable(getattr(worker, name, None)):
                raise TypeError(f"worker must provide {name}()")
        try:
            poll_interval_is_finite = math.isfinite(poll_interval_seconds)
        except (OverflowError, TypeError):
            poll_interval_is_finite = False
        if (
            isinstance(poll_interval_seconds, bool)
            or not isinstance(poll_interval_seconds, (int, float))
            or not poll_interval_is_finite
            or poll_interval_seconds <= 0
        ):
            raise ValueError("poll_interval_seconds must be positive and finite")
        for name, value in (
            ("max_active_executions", max_active_executions),
            ("max_recoveries_per_cycle", max_recoveries_per_cycle),
            ("max_consecutive_failures", max_consecutive_failures),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"{name} must be a positive integer")
        try:
            maximum_backoff_is_finite = math.isfinite(maximum_backoff_seconds)
        except (OverflowError, TypeError):
            maximum_backoff_is_finite = False
        if (
            isinstance(maximum_backoff_seconds, bool)
            or not isinstance(maximum_backoff_seconds, (int, float))
            or not maximum_backoff_is_finite
            or maximum_backoff_seconds < poll_interval_seconds
        ):
            raise ValueError(
                "maximum_backoff_seconds must be finite and >= poll_interval_seconds"
            )

        if idle_timeout_seconds is not None and (
            isinstance(idle_timeout_seconds, bool)
            or not isinstance(idle_timeout_seconds, (int, float))
            or not math.isfinite(idle_timeout_seconds)
            or idle_timeout_seconds <= 0
        ):
            raise ValueError("idle_timeout_seconds must be positive when supplied")

        self._worker = worker
        if type(recover_before_ready) is not bool:
            raise TypeError("recover_before_ready must be a bool")
        self._recover_before_ready = recover_before_ready
        self._startup_recovery = startup_recovery
        self._startup_recovery_complete = False
        self._poll_interval = float(poll_interval_seconds)
        self._idle_timeout = (
            float(idle_timeout_seconds)
            if idle_timeout_seconds is not None else None
        )
        self._last_activity_at = time.monotonic()
        self._max_active = max_active_executions
        self._max_recoveries = max_recoveries_per_cycle
        self._max_failures = max_consecutive_failures
        self._max_backoff = float(maximum_backoff_seconds)
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self._cycle_lock = threading.Lock()
        self._sessions: dict[tuple[str, str], Any] = {}
        self._state = "created"
        self._ready = False
        self._last_error: str | None = None
        self._deferred_recoveries = 0
        self._last_recovery_error: str | None = None
        self._last_recovery_error_type: str | None = None
        self._last_recovery_at: str | None = None
        self._last_recovery_outcome = "not_attempted"
        self._recovery_deferred_this_cycle = False
        self._consecutive_failures = 0
        self._cycles = 0
        self._recovered = 0
        self._dispatched = 0
        self._completed = 0

    def start(self) -> dict[str, object]:
        """Mark ready without claiming work during startup."""
        with self._lock:
            if self._state == "running":
                return self.snapshot()
            if self._state != "created":
                raise WorkerServiceError(
                    f"Cannot start worker service in state {self._state!r}"
                )
            # Recover durable detached-supervisor ACK intents before the
            # worker becomes ready to claim or dispatch new work. A failed
            # callback leaves the service in "created" and retryable.
            if self._startup_recovery is not None and not self._startup_recovery_complete:
                self._startup_recovery()
                self._startup_recovery_complete = True
            # Installed detached deployments opt into this barrier: restore
            # authenticated live sessions and durable output cursors before
            # reporting readiness or permitting any new task claim.
            if self._recover_before_ready:
                remaining_slots = max(0, self._max_active - len(self._sessions))
                for _ in range(min(self._max_recoveries, remaining_slots)):
                    session = self._worker.recover_next_execution()
                    if session is None:
                        # None can mean either an empty scan or a terminal item
                        # reconciled during this call; continue the bounded scan.
                        continue
                    key = (session.task_id, session.attempt_id)
                    if key in self._sessions:
                        raise WorkerServiceError("Startup recovery returned a duplicate execution session.")
                    self._sessions[key] = session
                    self._recovered += 1
                    self._last_activity_at = time.monotonic()
            self._state = "running"
            self._ready = True
            self._last_activity_at = time.monotonic()
            return self.snapshot()

    def request_shutdown(self) -> dict[str, object]:
        """Stop new claims and let currently supervised executions drain.

        Serialize the shutdown barrier with supervision cycles so a concurrent
        cycle cannot claim or recover additional work after this call returns.
        """
        with self._cycle_lock:
            with self._lock:
                if self._state in {"stopped", "failed"}:
                    return self.snapshot()
                if self._state == "created":
                    self._state = "stopped"
                    self._stop_event.set()
                    return self.snapshot()
                self._state = "stopping"
                self._ready = False
                self._stop_event.set()
                self._worker.request_shutdown()
                return self.snapshot()

    def run_once(self) -> dict[str, object]:
        """Perform one bounded supervision cycle, serializing concurrent callers."""
        with self._cycle_lock:
            return self._run_once()

    def _run_once(self) -> dict[str, object]:
        """Perform the supervision cycle while holding the cycle lock."""
        with self._lock:
            if self._state not in {"running", "stopping"}:
                raise WorkerServiceError(
                    f"Worker service is not active (state={self._state!r})"
                )
            stopping = self._state == "stopping"

        recovered = dispatched = completed = 0
        recovery_deferred = False

        # Reattach only to persisted executions. The worker enforces current
        # authorization and adapter-specific identity checks before reattach.
        if not stopping:
            for _ in range(self._max_recoveries):
                with self._lock:
                    at_capacity = len(self._sessions) >= self._max_active
                if at_capacity:
                    break
                try:
                    session = self._worker.recover_next_execution()
                    if session is not None:
                        key = (session.task_id, session.attempt_id)
                        with self._lock:
                            duplicate_session = key in self._sessions
                        if duplicate_session:
                            raise HarnessWorkerError(
                                "Recovery returned an execution that is already supervised; "
                                "the existing session was retained."
                            )
                except HarnessWorkerError as exc:
                    # A single persisted execution may require manual
                    # reconciliation or fail its current authorization check.
                    # Preserve the worker's lease/evidence and keep unrelated
                    # polling and dispatch moving; infrastructure failures
                    # still escape and consume the service failure budget.
                    recovery_deferred = True
                    with self._lock:
                        self._deferred_recoveries += 1
                        self._last_recovery_at = datetime.now(timezone.utc).isoformat()
                        self._last_recovery_outcome = "deferred"
                        self._last_recovery_error_type = type(exc).__name__
                        # HarnessWorkerError text is an authored, bounded
                        # operational diagnostic. Never persist arbitrary
                        # adapter exception text or exception reprs here.
                        self._last_recovery_error = (
                            " ".join(str(exc).split())[:800]
                        )
                    break
                if session is None:
                    # An empty scan is not proof that a previously deferred
                    # execution was reconciled. Retain the last actionable
                    # error until a later execution is successfully reattached.
                    with self._lock:
                        self._last_recovery_at = datetime.now(timezone.utc).isoformat()
                        self._last_recovery_outcome = "no_recoverable_execution"
                    break
                with self._lock:
                    self._sessions[key] = session
                    # A successful reattachment supersedes the previous
                    # transient recovery error; the deferred counter remains
                    # cumulative for operational history.
                    self._last_recovery_at = datetime.now(timezone.utc).isoformat()
                    self._last_recovery_outcome = "reattached"
                    self._last_recovery_error = None
                    self._last_recovery_error_type = None
                    self._recovered += 1
                recovered += 1

        # On poll failure retain the session; never release a live native task.
        with self._lock:
            sessions_to_poll = tuple(self._sessions.items())
        for key, session in sessions_to_poll:
            latest, result = self._worker.poll(session)
            status = getattr(result, "status", None)
            status = getattr(status, "value", status)
            normalized = status.strip().lower() if isinstance(status, str) else ""
            if normalized in {
                "succeeded", "success", "completed", "failed", "error",
                "interrupted", "cancelled", "canceled",
            }:
                with self._lock:
                    self._sessions.pop(key, None)
                    self._completed += 1
                completed += 1
            else:
                with self._lock:
                    self._sessions[key] = latest

        # A graceful stop never claims or recovers additional work.
        with self._lock:
            may_dispatch = not stopping and len(self._sessions) < self._max_active
        if may_dispatch:
            # Bound claims to the capacity available at the start of dispatch.
            # A faulty worker returning duplicate task/attempt identities must
            # not turn this loop into an unbounded claim cycle.
            with self._lock:
                dispatch_budget = max(0, self._max_active - len(self._sessions))
            for _ in range(dispatch_budget):
                with self._lock:
                    at_capacity = len(self._sessions) >= self._max_active
                if at_capacity:
                    break
                session = self._worker.claim_and_dispatch()
                if session is None:
                    break
                key = (session.task_id, session.attempt_id)
                with self._lock:
                    if key in self._sessions:
                        raise WorkerServiceError(
                            "Dispatch returned an execution that is already supervised; "
                            "refusing to replace its active session."
                        )
                    self._sessions[key] = session
                    self._dispatched += 1
                dispatched += 1

        with self._lock:
            self._cycles += 1
            # Counters are incremented at each successful state change above,
            # so a later failure in this cycle cannot erase completed work.
            self._consecutive_failures = 0
            self._last_error = None
            self._recovery_deferred_this_cycle = recovery_deferred
            if recovered or dispatched or completed or self._sessions:
                self._last_activity_at = time.monotonic()
            if self._state == "stopping" and not self._sessions:
                self._state = "stopped"
            return self.snapshot()

    def run_forever(self) -> dict[str, object]:
        """Run until graceful drain or the bounded failure budget is exhausted."""
        if self._state == "created":
            self.start()
        while self._state in {"running", "stopping"}:
            try:
                snapshot = self.run_once()
            except Exception as exc:
                with self._lock:
                    self._consecutive_failures += 1
                    # HarnessWorkerError messages are authored, bounded operational
                    # diagnostics (not arbitrary adapter exception text). Preserve
                    # the failing stage in health snapshots so detached terminal
                    # reconciliation failures can be diagnosed without logging
                    # exception reprs, request data, or credentials.
                    self._last_error = (
                        " ".join(str(exc).split())[:800]
                        if isinstance(exc, HarnessWorkerError)
                        else type(exc).__name__
                    )
                    if self._consecutive_failures >= self._max_failures:
                        self._state = "failed"
                        self._ready = False
                        self._worker.request_shutdown()
                        break
                    delay = min(
                        self._poll_interval * (2 ** (self._consecutive_failures - 1)),
                        self._max_backoff,
                    )
                self._stop_event.wait(delay)
                self._stop_event.clear()
                continue

            if (
                self._idle_timeout is not None
                and snapshot.get("active_execution_count") == 0
            ):
                with self._lock:
                    idle_elapsed = max(0.0, time.monotonic() - self._last_activity_at)
                if idle_elapsed >= self._idle_timeout:
                    # Use the same serialized shutdown barrier as an operator
                    # stop. A final cycle closes the claim gate before exit.
                    self.request_shutdown()
                    continue

            if self._state == "stopped":
                break
            self._stop_event.wait(self._poll_interval)
            self._stop_event.clear()

        return self.snapshot()

    def snapshot(self) -> dict[str, object]:
        """Return lifecycle state and aggregate execution counters."""
        with self._lock:
            worker_shutdown = self._worker.shutdown_snapshot()
            return {
                "state": self._state,
                "ready": self._ready,
                "worker_id": worker_shutdown.get("worker_id"),
                "active_execution_count": len(self._sessions),
                "active_task_ids": sorted({key[0] for key in self._sessions}),
                "cycles": self._cycles,
                "recovered": self._recovered,
                "dispatched": self._dispatched,
                "completed": self._completed,
                "deferred_recoveries": self._deferred_recoveries,
                "recovery_deferred": self._recovery_deferred_this_cycle,
                "last_recovery_error": self._last_recovery_error,
                "last_recovery_error_type": self._last_recovery_error_type,
                "last_recovery_at": self._last_recovery_at,
                "last_recovery_outcome": self._last_recovery_outcome,
                "consecutive_failures": self._consecutive_failures,
                "last_error": self._last_error,
                "idle_timeout_seconds": self._idle_timeout,
                "idle_seconds": round(max(0.0, time.monotonic() - self._last_activity_at), 3),
                "can_exit": self._state in {"stopped", "failed"}
                and not self._sessions,
            }

    def health_snapshot(self) -> dict[str, object]:
        """Combine supervisor state with worker execution health."""
        return {
            "service": self.snapshot(),
            "worker": self._worker.health_snapshot(),
        }
