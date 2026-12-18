"""Worker-to-harness execution bridge.

The worker owns the orchestration lease.
The harness adapter owns its native execution loop.
The execution coordinator owns persisted attempt tracking.
"""
from __future__ import annotations
from datetime import datetime, timezone
from integrations.contracts import HarnessExecution

from dataclasses import dataclass
from typing import Any, Callable

from core.orchestrator.models import AttemptStatus
from core.orchestrator.workers import WorkerLease
from .contracts import HarnessExecutionRequest


class HarnessWorkerError(RuntimeError):
    """Worker-to-harness coordination failure."""


@dataclass(frozen=True, slots=True)
class HarnessWorkerSession:
    lease: WorkerLease
    task_id: str
    attempt_id: str
    execution: Any

    @property
    def execution_id(self) -> str:
        value = getattr(self.execution, "execution_id", None)
        if not isinstance(value, str) or not value:
            raise HarnessWorkerError("Execution has no valid identifier.")
        return value


class HarnessWorker:
    """Claim tasks, dispatch attempts, and maintain worker leases.

    request_factory prepares the prompt, context, selected model,
    project scope and constraints. It receives the persisted task
    and attempt and must return a HarnessExecutionRequest.

    This class deliberately does not own task completion transitions.
    """

    def __init__(
        self,
        *,
        orchestration: Any,
        repository: Any,
        worker_coordinator: Any,
        execution_coordinator: Any,
        request_factory: Callable[[Any, Any], HarnessExecutionRequest],
        worker_id: str,
        lease_seconds: int = 60,
    ) -> None:
        if orchestration is None or repository is None:
            raise ValueError("orchestration and repository are required")
        if worker_coordinator is None or execution_coordinator is None:
            raise ValueError(
                "worker_coordinator and execution_coordinator are required"
            )
        if not callable(request_factory):
            raise TypeError("request_factory must be callable")
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        if (
            not isinstance(lease_seconds, int)
            or isinstance(lease_seconds, bool)
            or not 5 <= lease_seconds <= 3600
        ):
            raise ValueError("lease_seconds must be between 5 and 3600")

        for name in ("claim_next_task", "heartbeat"):
            if not callable(getattr(orchestration, name, None)):
                raise TypeError(f"orchestration must provide {name}")

        for name in ("get_task", "get_attempts"):
            if not callable(getattr(repository, name, None)):
                raise TypeError(f"repository must provide {name}")

        for name in ("start", "poll", "cancel"):
            if not callable(getattr(execution_coordinator, name, None)):
                raise TypeError(
                    f"execution_coordinator must provide {name}"
                )

        if not callable(getattr(worker_coordinator, "release", None)):
            raise TypeError("worker_coordinator must provide release")

        self._orchestration = orchestration
        self._repository = repository
        self._workers = worker_coordinator
        self._executions = execution_coordinator
        self._request_factory = request_factory
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._accepting_work = True
        self._shutdown_requested = False
        self._active_sessions = {}

    def claim_and_dispatch(self) -> HarnessWorkerSession | None:
        """Claim one task and dispatch its persisted current attempt.

        The worker never creates an attempt here. Attempt creation and
        task assignment must already have happened in orchestration.
        """
        if not getattr(self, "_accepting_work", True):
            return None

        lease = self._orchestration.claim_next_task(
            worker_id=self._worker_id,
            lease_seconds=self._lease_seconds,
        )
        if lease is None:
            return None

        task_id = str(lease.task_id)
        attempt_id = None

        try:
            task = self._repository.get_task(task_id)
            if task is None:
                raise HarnessWorkerError(
                    f"Claimed task disappeared: {task_id}"
                )

            attempt_id = getattr(task, "current_attempt_id", None)
            if not attempt_id:
                raise HarnessWorkerError(
                    "Claimed task has no persisted current attempt. "
                    "No duplicate attempt was created."
                )

            attempts = self._repository.get_attempts(task_id)
            attempt = next(
                (
                    item for item in attempts
                    if str(item.id) == str(attempt_id)
                ),
                None,
            )

            if attempt is None:
                raise HarnessWorkerError(
                    "Current attempt was not found in the repository."
                )

            if attempt.status != AttemptStatus.QUEUED:
                raise HarnessWorkerError(
                    f"Current attempt is not queued: {attempt.status.value}"
                )

            request = self._request_factory(task, attempt)

            if not isinstance(request, HarnessExecutionRequest):
                raise TypeError(
                    "request_factory must return HarnessExecutionRequest"
                )

            if (
                str(request.task_id) != task_id
                or str(request.attempt_id) != str(attempt_id)
            ):
                raise HarnessWorkerError(
                    "Execution request task/attempt does not match "
                    "the claimed task."
                )

            execution = self._executions.start(
                request,
                actor=self._worker_id,
            )

            return self._remember_session(HarnessWorkerSession(
                lease=lease,
                task_id=task_id,
                attempt_id=str(attempt_id),
                execution=execution,
            ))

        except Exception as exc:
            try:
                # Only a queued attempt with no dispatch intent is a definite
                # pre-dispatch failure. The database finalizes it atomically.
                current = None
                if attempt_id is not None:
                    attempts = self._repository.get_attempts(task_id)
                    current = next(
                        (
                            item for item in attempts
                            if str(item.id) == str(attempt_id)
                        ),
                        None,
                    )
                metadata = dict(current.metadata or {}) if current else {}

                if (
                    current is not None
                    and current.status == AttemptStatus.QUEUED
                    and not metadata.get("dispatch_state")
                ):
                    self._orchestration.fail_pre_dispatch_execution(
                        lease,
                        str(attempt_id),
                        failure_type=type(exc).__name__,
                        actor=self._worker_id,
                    )
                    raise HarnessWorkerError(
                        "Execution failed before native dispatch. "
                        "The attempt and task were atomically finalized as failed."
                    ) from exc

            except HarnessWorkerError:
                raise
            except Exception as recovery_exc:
                raise HarnessWorkerError(
                    "Dispatch failed and safe pre-dispatch finalization could not "
                    "be completed. The lease is retained; inspect persisted "
                    "attempt state before retrying."
                ) from recovery_exc

            # A persisted dispatch intent means native execution may exist.
            # Preserve the lease and evidence; never automatically redispatch.
            raise HarnessWorkerError(
                f"Dispatch failed: {type(exc).__name__}. "
                "The lease is retained for reconciliation."
            ) from exc

    def recover_next_execution(self) -> HarnessWorkerSession | None:
        """Reattach to an existing Codex process under a fresh worker lease.

        Failed reattachment blocks the attempt from automatic recovery when
        that state can be persisted. It never redispatches the execution.
        """
        lease = self._orchestration.claim_recoverable_task(
            worker_id=self._worker_id,
            lease_seconds=self._lease_seconds,
        )
        if lease is None:
            return None

        task_id = str(lease.task_id)
        task = None
        attempt = None
        attempt_id = None

        try:
            task = self._repository.get_task(task_id)
            if task is None:
                raise HarnessWorkerError(
                    "Recovered task disappeared from persistence."
                )

            current_attempt_id = getattr(
                task, "current_attempt_id", None
            )
            if not current_attempt_id:
                raise HarnessWorkerError(
                    "Recovered task has no current attempt."
                )

            attempt_id = str(current_attempt_id)
            attempts = self._repository.get_attempts(task_id)
            attempt = next(
                (
                    item for item in attempts
                    if str(item.id) == attempt_id
                ),
                None,
            )
            if attempt is None:
                raise HarnessWorkerError(
                    "Recovered execution attempt was not found."
                )

            metadata = dict(attempt.metadata or {})
            terminal_statuses = {
                "succeeded", "failed", "cancelled", "interrupted"
            }

            if attempt.status.value in terminal_statuses:
                required_identity = (
                    "harness_execution_id",
                    "native_process_id",
                    "native_manifest_path",
                    "native_session_id",
                )
                identity_complete = all(
                    isinstance(metadata.get(key), str)
                    and bool(metadata[key].strip())
                    for key in required_identity
                )
                if (
                    attempt.harness_id != "codex"
                    or metadata.get("dispatch_state") != "started"
                    or not identity_complete
                    or attempt.started_at is None
                    or not metadata.get("last_reconciled_at")
                    or metadata.get("last_native_status") != attempt.status.value
                ):
                    raise HarnessWorkerError(
                        "Terminal recovery lacks valid reconciliation evidence."
                    )

                try:
                    self._orchestration.finalize_execution(
                        lease,
                        attempt_id,
                        actor=f"recovery:{self._worker_id}",
                    )
                except Exception as finalize_exc:
                    raise HarnessWorkerError(
                        "Terminal recovery finalization failed; reconciliation "
                        "evidence and the recovery lease were preserved."
                    ) from finalize_exc

                return None

            if (
                attempt.status.value != "running"
                or attempt.harness_id != "codex"
                or metadata.get("dispatch_state") != "started"
                or not metadata.get("harness_execution_id")
                or not metadata.get("native_process_id")
                or not metadata.get("native_manifest_path")
                or not metadata.get("native_session_id")
                or attempt.started_at is None
            ):
                raise HarnessWorkerError(
                    "Persisted execution identity is incomplete or "
                    "ineligible for automatic recovery."
                )

            # poll() may reattach only after validating the native process
            # identity. It never starts a replacement execution.
            result = self._executions.poll(
                task_id,
                attempt_id,
                actor=f"recovery:{self._worker_id}",
            )

            execution = HarnessExecution(
                execution_id=str(metadata["harness_execution_id"]),
                harness_id="codex",
                task_id=task_id,
                attempt_id=attempt_id,
                status=str(result.status),
                started_at=attempt.started_at,
                native_session_id=str(metadata["native_session_id"]),
                metadata={
                    "recovered": "true",
                    "process_id": str(metadata["native_process_id"]),
                    "manifest_path": str(metadata["native_manifest_path"]),
                    "event_log_path": str(
                        metadata.get("native_event_log_path", "")
                    ),
                },
            )

            return self._remember_session(HarnessWorkerSession(
                lease=lease,
                task_id=task_id,
                attempt_id=attempt_id,
                execution=execution,
            ))

        except Exception as exc:
            # Re-read persisted state. The local attempt may be stale if poll()
            # changed its status before raising.
            block_error = None

            try:
                if attempt_id is None:
                    latest_task = self._repository.get_task(task_id)
                    latest_attempt_id = getattr(
                        latest_task, "current_attempt_id", None
                    ) if latest_task is not None else None
                    attempt_id = (
                        str(latest_attempt_id)
                        if latest_attempt_id else None
                    )

                if attempt_id is not None:
                    latest_attempts = self._repository.get_attempts(task_id)
                    latest_attempt = next(
                        (
                            item for item in latest_attempts
                            if str(item.id) == attempt_id
                        ),
                        None,
                    )

                    if (
                        latest_attempt is not None
                        and latest_attempt.status.value == "running"
                    ):
                        from dataclasses import replace

                        blocked_metadata = dict(
                            latest_attempt.metadata or {}
                        )
                        blocked_metadata["recovery_blocked"] = True
                        blocked_metadata["recovery_blocked_at"] = (
                            datetime.now(timezone.utc).isoformat()
                        )
                        blocked_metadata["recovery_block_reason"] = (
                            type(exc).__name__
                        )

                        blocked = replace(
                            latest_attempt,
                            metadata=blocked_metadata,
                        )
                        self._repository.update_attempt(
                            blocked,
                            expected_status=latest_attempt.status,
                            actor=f"recovery:{self._worker_id}",
                        )

            except Exception as persistence_exc:
                block_error = persistence_exc

            if block_error is not None:
                raise HarnessWorkerError(
                    "Codex recovery failed and the attempt's blocked state "
                    "could not be confirmed as persisted. No redispatch was "
                    "attempted. The recovery lease was not deliberately "
                    "released; inspect its current owner and expiry before "
                    "any further recovery."
                ) from block_error

            raise HarnessWorkerError(
                "Existing Codex execution could not be safely reattached. "
                "No redispatch was attempted. The attempt was marked "
                "recovery-blocked if it remained running. Inspect the "
                "recovery lease before any further action."
            ) from exc

    def heartbeat(
        self,
        session: HarnessWorkerSession,
    ) -> HarnessWorkerSession:
        """Renew the worker lease without affecting native execution."""
        self._validate_session(session)

        try:
            renewed = self._orchestration.heartbeat(
                session.lease,
                lease_seconds=self._lease_seconds,
            )
        except Exception as exc:
            raise HarnessWorkerError(
                "Worker lease renewal failed. Native execution state "
                "must be reconciled independently."
            ) from exc

        return self._remember_session(HarnessWorkerSession(
            lease=renewed,
            task_id=session.task_id,
            attempt_id=session.attempt_id,
            execution=session.execution,
        ))

    def poll(
        self,
        session: HarnessWorkerSession,
    ) -> tuple[HarnessWorkerSession, Any]:
        """Renew the lease, then poll and reconcile native execution."""
        renewed = self.heartbeat(session)

        try:
            result = self._executions.poll(
                renewed.task_id,
                renewed.attempt_id,
                actor=self._worker_id,
            )
        except Exception as exc:
            raise HarnessWorkerError(
                "Native execution polling failed. The renewed lease "
                "remains valid; retain the latest session."
            ) from exc


        raw_status = getattr(result, "status", None)
        raw_status = getattr(raw_status, "value", raw_status)
        normalized = (
            raw_status.strip().lower()
            if isinstance(raw_status, str) else ""
        )

        terminal = {
            "succeeded", "success", "completed",
            "failed", "error", "interrupted",
            "cancelled", "canceled",
        }

        if normalized in terminal:
            try:
                pending = self._orchestration.get_pending_worker_control(
                    renewed.lease
                )
            except Exception as exc:
                raise HarnessWorkerError(
                    "Unable to verify task controls before finalization."
                ) from exc

            if pending is not None:
                try:
                    acknowledged = self._orchestration.apply_worker_control(
                        renewed.lease
                    )
                except Exception as exc:
                    raise HarnessWorkerError(
                        "Terminal task control could not be acknowledged. "
                        "Reconcile task, attempt, and lease state before continuing."
                    ) from exc

                if acknowledged is None:
                    raise HarnessWorkerError(
                        "A pending task control was not acknowledged. "
                        "Retain the latest session and reconcile task state."
                    )
            else:
                try:
                    self._orchestration.finalize_execution(
                        renewed.lease,
                        renewed.attempt_id,
                        actor=self._worker_id,
                    )
                except Exception as exc:
                    raise HarnessWorkerError(
                        "Terminal execution could not be finalized. "
                        "Reconcile task and lease state before continuing."
                    ) from exc

        if normalized in terminal:
            self._forget_session(renewed)
        return renewed, result

    def checkpoint(
        self,
        session: HarnessWorkerSession,
    ) -> tuple[HarnessWorkerSession, Any]:
        """Safely process one pending task control.

        Pause is acknowledged only after the current native execution
        reaches a terminal state. The adapter has no native pause API.

        Cancellation is requested once per checkpoint cycle and is
        acknowledged only after native execution is terminal.

        Returns (latest_session, outcome). Outcome is a dictionary
        describing the checkpoint. A None action means no control
        was pending.
        """
        renewed = self.heartbeat(session)

        try:
            pending = self._orchestration.get_pending_worker_control(
                renewed.lease
            )
        except Exception as exc:
            raise HarnessWorkerError(
                "Unable to read pending worker control; "
                "no control was acknowledged."
            ) from exc

        if pending is None:
            return renewed, {
                "action": None,
                "acknowledged": False,
                "execution_status": None,
            }

        action = getattr(pending, "action", None)
        if action not in ("pause", "cancel"):
            raise HarnessWorkerError(
                "Worker received an unsupported control action."
            )

        if action == "cancel":
            try:
                # Cancellation is idempotently requested at checkpoints.
                self._executions.cancel(
                    renewed.task_id,
                    renewed.attempt_id,
                )
            except Exception as exc:
                raise HarnessWorkerError(
                    "Native cancellation request failed; "
                    "control remains pending."
                ) from exc

        # For pause, allow the current native execution to finish.
        # For cancel, check whether the cancellation has taken effect.
        try:
            result = self._executions.poll(
                renewed.task_id,
                renewed.attempt_id,
                actor=self._worker_id,
            )
        except Exception as exc:
            raise HarnessWorkerError(
                "Native execution status could not be confirmed; "
                "control remains pending."
            ) from exc

        raw_status = getattr(result, "status", None)
        raw_status = getattr(raw_status, "value", raw_status)

        if not isinstance(raw_status, str):
            raise HarnessWorkerError(
                "Native execution returned an invalid status."
            )

        normalized = raw_status.strip().lower()
        terminal_statuses = {
            "succeeded",
            "success",
            "completed",
            "failed",
            "error",
            "interrupted",
            "cancelled",
            "canceled",
        }

        if normalized not in terminal_statuses:
            return renewed, {
                "action": action,
                "acknowledged": False,
                "execution_status": normalized,
                "reason": (
                    "Waiting for native execution to finish."
                    if action == "pause"
                    else "Waiting for native cancellation to finish."
                ),
            }

        try:
            acknowledged = self._orchestration.apply_worker_control(
                renewed.lease
            )
        except Exception as exc:
            raise HarnessWorkerError(
                "Native execution is terminal, but control "
                "acknowledgement failed. Reconcile before proceeding."
            ) from exc

        if acknowledged is None:
            raise HarnessWorkerError(
                "Control request disappeared before acknowledgement."
            )

        self._forget_session(renewed)
        return renewed, {
            "action": action,
            "acknowledged": True,
            "task_status": getattr(
                acknowledged, "value", str(acknowledged)
            ),
            "execution_status": normalized,
        }

    def cancel(self, session: HarnessWorkerSession) -> Any:
        """Request native cancellation without releasing the lease."""
        self._validate_session(session)

        try:
            return self._executions.cancel(
                session.task_id,
                session.attempt_id,
            )
        except Exception as exc:
            raise HarnessWorkerError(
                f"Native cancellation failed: {type(exc).__name__}"
            ) from exc

    def release(self, session: HarnessWorkerSession) -> bool:
        """Explicitly release the lease after orchestration handoff.

        Releasing a lease does not stop a native harness process.
        Do not release while this worker is still responsible for
        monitoring or reconciling the execution.
        """
        self._validate_session(session)

        try:
            released = bool(self._workers.release(session.lease))
            if released:
                self._forget_session(session)
            return released
        except Exception as exc:
            raise HarnessWorkerError(
                f"Worker lease release failed: {type(exc).__name__}"
            ) from exc

    @staticmethod
    def _validate_session(session: HarnessWorkerSession) -> None:
        if not isinstance(session, HarnessWorkerSession):
            raise TypeError("session must be a HarnessWorkerSession")



    def _remember_session(self, session: HarnessWorkerSession) -> HarnessWorkerSession:
        """Track the latest session for an active task."""
        self._active_sessions[(session.task_id, session.attempt_id)] = session
        return session

    def _forget_session(self, session: HarnessWorkerSession) -> None:
        """Forget a session only when its task/attempt identity matches."""
        key = (session.task_id, session.attempt_id)
        self._active_sessions.pop(key, None)

    def request_shutdown(self) -> dict[str, object]:
        """Stop new claims without cancelling or releasing active executions."""
        self._shutdown_requested = True
        self._accepting_work = False
        return self.shutdown_snapshot()

    def shutdown_snapshot(self) -> dict[str, object]:
        """Report whether this worker can safely exit its supervision role."""
        return {
            "worker_id": self._worker_id,
            "accepting_work": self._accepting_work,
            "shutdown_requested": self._shutdown_requested,
            "active_session_count": len(self._active_sessions),
            "can_exit": not self._active_sessions,
            "active_task_ids": sorted({
                task_id for task_id, attempt_id in self._active_sessions
            }),
        }

    def health_snapshot(
        self,
        *,
        stuck_after_seconds: int = 900,
    ) -> dict[str, object]:
        """Report health and suspected stalls without automatic intervention."""
        if (
            not isinstance(stuck_after_seconds, int)
            or isinstance(stuck_after_seconds, bool)
            or stuck_after_seconds < 1
        ):
            raise ValueError("stuck_after_seconds must be a positive integer")

        now = datetime.now(timezone.utc)
        active = []
        degraded = False

        for key, session in sorted(self._active_sessions.items()):
            item = {
                "task_id": session.task_id,
                "attempt_id": session.attempt_id,
                "execution_id": None,
                "execution_status": None,
                "started_at": None,
                "last_reconciled_at": None,
                "lease_expires_at": None,
                "age_seconds": None,
                "classification": "unknown",
                "intervention": "none",
            }

            expiry = getattr(session.lease, "expires_at", None)
            if isinstance(expiry, datetime):
                item["lease_expires_at"] = expiry.isoformat()

            try:
                item["execution_id"] = session.execution_id
            except Exception:
                degraded = True

            snapshot_method = getattr(
                self._executions, "execution_snapshot", None
            )

            if callable(snapshot_method):
                try:
                    persisted = snapshot_method(
                        session.task_id, session.attempt_id
                    )
                    item["execution_status"] = persisted.get("status")
                    item["started_at"] = persisted.get("started_at")
                    item["last_reconciled_at"] = persisted.get(
                        "last_reconciled_at"
                    )
                    if not item["execution_id"]:
                        item["execution_id"] = persisted.get("execution_id")
                except Exception:
                    degraded = True
            else:
                status = getattr(session.execution, "status", None)
                item["execution_status"] = getattr(status, "value", status)
                started = getattr(session.execution, "started_at", None)
                if isinstance(started, datetime):
                    item["started_at"] = started.isoformat()

            timestamp = (
                item["last_reconciled_at"] or item["started_at"]
            )

            if timestamp:
                try:
                    if isinstance(timestamp, datetime):
                        observed = timestamp
                    else:
                        observed = datetime.fromisoformat(
                            str(timestamp).replace("Z", "+00:00")
                        )

                    if observed.tzinfo is None:
                        raise ValueError("Timestamp lacks timezone.")

                    age = max(0, (now - observed).total_seconds())
                    item["age_seconds"] = int(age)

                    status = item["execution_status"]
                    status = getattr(status, "value", status)

                    terminal = {
                        "succeeded", "success", "completed",
                        "failed", "error", "interrupted",
                        "cancelled", "canceled",
                    }

                    if (
                        isinstance(status, str)
                        and status.strip().lower() in terminal
                    ):
                        item["classification"] = (
                            "terminal_pending_reconciliation"
                        )
                    elif age >= stuck_after_seconds:
                        item["classification"] = "suspected_stuck"
                    else:
                        item["classification"] = "healthy"

                except (TypeError, ValueError, OverflowError):
                    degraded = True

            active.append(item)

        return {
            "worker_id": self._worker_id,
            "health": "degraded" if degraded else "available",
            "accepting_work": self._accepting_work,
            "shutdown_requested": self._shutdown_requested,
            "active_session_count": len(active),
            "active_sessions": active,
            "checked_at": now.isoformat(),
            "stuck_after_seconds": stuck_after_seconds,
        }
