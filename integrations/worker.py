"""Worker-to-harness execution bridge.

The worker owns the orchestration lease.
The harness adapter owns its native execution loop.
The execution coordinator owns persisted attempt tracking.
"""
from __future__ import annotations
from datetime import datetime, timezone
import inspect
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping

from core.orchestrator.models import AttemptStatus, TaskStatus
from integrations.windows_supervisor_ack_outbox import PostgresSupervisorAckOutbox
from integrations.windows_supervisor_reconciliation import PostgresSupervisorReconciliationStore
from core.orchestrator.native_sessions import (
    NativeSessionAffinityRepository,
    native_session_scope_hash,
)
from core.orchestrator.workers import WorkerLease
from core.policies.authorization import (
    AuthorizationContext,
    AuthorizationOutcome,
    AuthorizationPolicyEvaluator,
    compute_policy_context_fingerprint,
    evaluate_authorization,
    verify_approval_for_dispatch,
    verify_recovery_authorization,
)
from .contracts import (
    ExecutionRecoveryCapability,
    HarnessExecution,
    HarnessExecutionRequest,
)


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
        request_factory: Callable[..., HarnessExecutionRequest],
        worker_id: str,
        lease_seconds: int = 60,
        authorization_evaluator: AuthorizationPolicyEvaluator | None = None,
        context_builder: Callable[[Any], Any] | None = None,
        policy_context_provider: Callable[[Any, Any, Any], Mapping[str, Any]] | None = None,
        enforce_trusted_dispatch: bool = False,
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

        if enforce_trusted_dispatch:
            if authorization_evaluator is None:
                raise ValueError(
                    "authorization_evaluator is required when trusted dispatch is enforced"
                )
            if not callable(context_builder):
                raise ValueError(
                    "context_builder is required when trusted dispatch is enforced"
                )
            for name in (
                "find_ready_task",
                "claim_authorized_task",
                "record_approval_required",
                "record_authorization_failure",
            ):
                if not callable(getattr(orchestration, name, None)):
                    raise TypeError(f"orchestration must provide {name}")
            if not callable(getattr(repository, "list_events", None)):
                raise TypeError("repository must provide list_events")

        self._orchestration = orchestration
        self._repository = repository
        database = getattr(repository, "database", None)
        self._native_session_affinities = (
            NativeSessionAffinityRepository(database)
            if database is not None else None
        )
        self._supervisor_ack_outbox = (
            PostgresSupervisorAckOutbox(database)
            if database is not None else None
        )
        self._supervisor_reconciliation = (
            PostgresSupervisorReconciliationStore(database)
            if database is not None else None
        )
        self._workers = worker_coordinator
        self._executions = execution_coordinator
        self._request_factory = request_factory
        self._worker_id = worker_id
        self._lease_seconds = lease_seconds
        self._authorization_evaluator = authorization_evaluator
        self._context_builder = context_builder
        self._policy_context_provider = policy_context_provider
        self._enforce_trusted_dispatch = bool(enforce_trusted_dispatch)
        self._accepting_work = True
        self._shutdown_requested = False
        self._active_sessions = {}
        self._terminal_ack_pending: set[tuple[str, str]] = set()
        self._terminal_affinity_finished: set[tuple[str, str]] = set()

    def _build_auth_context(
        self,
        task: Any,
        attempt: Any | None,
        context_result: Any | None,
    ) -> AuthorizationContext:
        request = task.request
        base_meta: dict[str, Any] = {
            "attempt_id": str(attempt.id) if attempt is not None else None,
            "attempt_count": getattr(task, "attempt_count", 0),
            "role_id": getattr(attempt, "role_id", None) if attempt is not None else None,
            "harness_id": getattr(attempt, "harness_id", None) if attempt is not None else None,
            "model_id": getattr(attempt, "model_id", None) if attempt is not None else None,
        }
        provider = getattr(self, "_policy_context_provider", None)
        if callable(provider):
            extra = provider(task, attempt, context_result)
            if isinstance(extra, Mapping):
                base_meta.update(extra)

        fingerprint = compute_policy_context_fingerprint(
            project_id=request.project_id,
            checkout_id=request.checkout_id,
            requirements=request.authorization_requirements,
            policy_context=base_meta,
        )
        return AuthorizationContext(
            task_id=str(task.id),
            task_version=task.version,
            project_id=request.project_id,
            checkout_id=request.checkout_id,
            requirements=request.authorization_requirements,
            policy_context_fingerprint=fingerprint,
            metadata=base_meta,
        )

    def _invoke_context_builder(self, task: Any, events: Any) -> Any:
        context_builder = self._context_builder
        sig = inspect.signature(context_builder)
        params = sig.parameters
        accepts_kwargs = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in params.values()
        )
        if "events" in params or accepts_kwargs:
            return context_builder(task, events=events)
        return context_builder(task)

    def _invoke_request_factory(
        self,
        task: Any,
        attempt: Any,
        context_result: Any,
        events: Any,
    ) -> HarnessExecutionRequest:
        sig = inspect.signature(self._request_factory)
        params = sig.parameters
        accepts_kwargs = any(
            p.kind == inspect.Parameter.VAR_KEYWORD
            for p in params.values()
        )
        kwargs = {}
        if "context_result" in params or accepts_kwargs:
            kwargs["context_result"] = context_result
        if "events" in params or accepts_kwargs:
            kwargs["events"] = events
        if kwargs:
            return self._request_factory(task, attempt, **kwargs)
        positional = [
            p for p in params.values()
            if p.kind in (
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            )
        ]
        if len(positional) >= 3 or any(
            p.kind == inspect.Parameter.VAR_POSITIONAL for p in params.values()
        ):
            return self._request_factory(task, attempt, context_result)
        return self._request_factory(task, attempt)

    def _prepare_native_session_request(
        self, request: HarnessExecutionRequest
    ) -> HarnessExecutionRequest:
        """Reserve an explicitly requested native session before dispatch."""
        request_metadata = getattr(request, "metadata", {})
        affinity_key = request_metadata.get("native_session_affinity_key")
        if affinity_key is None:
            return request
        if not isinstance(affinity_key, str) or not affinity_key.strip():
            raise HarnessWorkerError("Native session affinity key is invalid.")
        repository = getattr(self, "_native_session_affinities", None)
        if repository is None:
            raise HarnessWorkerError(
                "Native session affinity was requested but durable PostgreSQL "
                "affinity storage is unavailable."
            )
        harness_id = request_metadata.get("harness_id")
        model_id = request.model_id or request_metadata.get("model")
        if not isinstance(harness_id, str) or not harness_id.strip():
            raise HarnessWorkerError("Native session affinity requires harness_id.")
        if not isinstance(model_id, str) or not model_id.strip():
            raise HarnessWorkerError("Native session affinity requires model_id.")
        scope = {
            "affinity_key": affinity_key,
            "project_id": request.project_id,
            "checkout_id": request.checkout_id,
            "harness_id": harness_id,
            "model_id": model_id,
            "role_id": request.role_id,
        }
        try:
            session_id = repository.reserve(
                **scope,
                worker_id=self._worker_id,
                task_id=request.task_id,
                attempt_id=request.attempt_id,
            )
            scope_hash = native_session_scope_hash(**scope)
        except Exception as exc:
            raise HarnessWorkerError(
                f"Native session affinity reservation failed: {type(exc).__name__}"
            ) from exc
        metadata = dict(request_metadata)
        metadata.pop("native_session_affinity_key", None)
        metadata["native_session_affinity_scope_hash"] = scope_hash
        if session_id:
            metadata["native_session_id"] = session_id
        return replace(request, metadata=metadata)

    def _finish_native_session_affinity(
        self, task_id: str, attempt_id: str
    ) -> None:
        """Release a terminal session, or quarantine missing/uncertain identity."""
        repository = getattr(self, "_native_session_affinities", None)
        if repository is None:
            return
        attempts = self._repository.get_attempts(task_id)
        attempt = next(
            (item for item in attempts if str(item.id) == str(attempt_id)),
            None,
        )
        if attempt is None:
            raise HarnessWorkerError(
                "Cannot finalize native session affinity: attempt is missing."
            )
        metadata = dict(attempt.metadata or {})
        scope_hash = metadata.get("native_session_affinity_scope_hash")
        if not isinstance(scope_hash, str) or not scope_hash:
            return
        try:
            session_id = metadata.get("native_session_id")
            if isinstance(session_id, str) and session_id:
                repository.record_session_for_scope(
                    scope_hash=scope_hash,
                    worker_id=self._worker_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    native_session_id=session_id,
                )
            repository.finish_for_scope(
                scope_hash=scope_hash,
                worker_id=self._worker_id,
                task_id=task_id,
                attempt_id=attempt_id,
                terminal_confirmed=True,
            )
        except Exception as exc:
            raise HarnessWorkerError(
                "Terminal execution was finalized, but native session affinity "
                f"could not be safely released: {type(exc).__name__}."
            ) from exc

    def _quarantine_native_session_affinity(
        self, request: HarnessExecutionRequest | None
    ) -> None:
        repository = getattr(self, "_native_session_affinities", None)
        if request is None or repository is None:
            return
        scope_hash = getattr(request, "metadata", {}).get(
            "native_session_affinity_scope_hash"
        )
        if not isinstance(scope_hash, str) or not scope_hash:
            return
        try:
            repository.finish_for_scope(
                scope_hash=scope_hash,
                worker_id=self._worker_id,
                task_id=request.task_id,
                attempt_id=request.attempt_id,
                terminal_confirmed=False,
            )
        except Exception:
            # Preserve the reservation if its ownership cannot be proven.
            pass

    def _claim_and_dispatch_trusted(self) -> HarnessWorkerSession | None:
        """Identify READY task, prepare context & evaluate policy before claiming."""
        candidate = self._orchestration.find_ready_task()
        if candidate is None:
            return None

        task_id = str(candidate.id)
        task = self._repository.get_task(task_id)
        if task is None or task.status != TaskStatus.READY:
            return None

        attempt_id = getattr(task, "current_attempt_id", None)
        if not attempt_id:
            raise HarnessWorkerError(
                "Ready task has no persisted current attempt. No lease was acquired."
            )

        attempts = self._repository.get_attempts(task_id)
        attempt = next(
            (item for item in attempts if str(item.id) == str(attempt_id)),
            None,
        )
        if attempt is None:
            raise HarnessWorkerError(
                "Current attempt was not found in the repository."
            )
        if attempt.status != AttemptStatus.QUEUED or (attempt.metadata or {}).get("dispatch_state"):
            return None

        events = self._repository.list_events(task_id)

        # Prepare execution context outside any database transaction.
        if task.request.checkout_id is not None and task.request.project_id is None:
            raise HarnessWorkerError(
                "Task specifies checkout_id without project_id; refusing dispatch."
            )

        context_builder = getattr(self, "_context_builder", None)
        if not callable(context_builder):
            raise HarnessWorkerError(
                "Trusted context_builder is not configured."
            )

        try:
            context_result = self._invoke_context_builder(task, events)
        except Exception as exc:
            raise HarnessWorkerError(
                f"Context preparation failed before claiming: {type(exc).__name__}"
            ) from exc

        if task.request.project_id is not None:
            if getattr(context_result, "project_id", None) != task.request.project_id:
                raise HarnessWorkerError(
                    "Prepared context project_id does not match task request."
                )
        if task.request.checkout_id is not None:
            if (
                getattr(context_result, "checkout_location_id", None)
                != task.request.checkout_id
            ):
                raise HarnessWorkerError(
                    "Prepared context checkout_id does not match task request."
                )

        prepared_request = self._invoke_request_factory(
            task, attempt, context_result, events
        )
        if not isinstance(prepared_request, HarnessExecutionRequest):
            raise TypeError(
                "request_factory must return HarnessExecutionRequest"
            )
        if (
            str(prepared_request.task_id) != task_id
            or str(prepared_request.attempt_id) != str(attempt_id)
        ):
            raise HarnessWorkerError(
                "Execution request task/attempt does not match the candidate task."
            )
        if (
            task.request.project_id is not None
            and prepared_request.project_id != task.request.project_id
        ):
            raise HarnessWorkerError(
                "Prepared execution request project_id does not match task."
            )
        if (
            task.request.checkout_id is not None
            and prepared_request.checkout_id != task.request.checkout_id
        ):
            raise HarnessWorkerError(
                "Prepared execution request checkout_id does not match task."
            )

        evaluator = getattr(self, "_authorization_evaluator", None)
        auth_context = self._build_auth_context(task, attempt, context_result)
        decision = evaluate_authorization(evaluator, auth_context)

        if decision.outcome in (
            AuthorizationOutcome.DENIED,
            AuthorizationOutcome.UNKNOWN,
        ):
            self._orchestration.record_authorization_failure(
                task_id,
                expected_version=task.version,
                decision=decision,
                actor=self._worker_id,
            )
            return None

        if decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
            approved, _ = verify_approval_for_dispatch(
                events,
                requirements=task.request.authorization_requirements,
                policy_context_fingerprint=decision.policy_context_fingerprint,
            )
            if not approved:
                self._orchestration.record_approval_required(
                    task_id,
                    expected_version=task.version,
                    decision=decision,
                    actor=self._worker_id,
                )
                return None

        lease = self._orchestration.claim_authorized_task(
            worker_id=self._worker_id,
            task_id=task_id,
            expected_version=task.version,
            expected_requirements=task.request.authorization_requirements,
            decision=decision,
            evaluator=evaluator,
            auth_context_builder=lambda locked_task, locked_attempt: (
                self._build_auth_context(
                    locked_task, locked_attempt, context_result
                )
            ),
            lease_seconds=self._lease_seconds,
        )
        if lease is None:
            return None

        try:
            prepared_request = self._prepare_native_session_request(prepared_request)
            execution = self._executions.start(
                prepared_request,
                actor=self._worker_id,
            )
            return self._remember_session(HarnessWorkerSession(
                lease=lease,
                task_id=task_id,
                attempt_id=str(attempt_id),
                execution=execution,
            ))
        except Exception as exc:
            self._quarantine_native_session_affinity(prepared_request)
            try:
                current = None
                attempts = self._repository.get_attempts(task_id)
                current = next(
                    (item for item in attempts if str(item.id) == str(attempt_id)),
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

            raise HarnessWorkerError(
                f"Dispatch failed: {type(exc).__name__}. "
                "The lease is retained for reconciliation."
            ) from exc

    def claim_and_dispatch(self) -> HarnessWorkerSession | None:
        """Claim one task and dispatch its persisted current attempt.

        The worker never creates an attempt here. Attempt creation and
        task assignment must already have happened in orchestration.
        """
        if not getattr(self, "_accepting_work", True):
            return None

        if getattr(self, "_enforce_trusted_dispatch", False) or (
            getattr(self, "_authorization_evaluator", None) is not None
        ):
            return self._claim_and_dispatch_trusted()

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

            request = self._prepare_native_session_request(request)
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
            self._quarantine_native_session_affinity(locals().get("request"))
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
        """Reauthorize before claiming and reattaching to an existing execution."""
        context_result = None
        events = None
        trusted = bool(getattr(self, "_enforce_trusted_dispatch", False)) or (
            getattr(self, "_authorization_evaluator", None) is not None
        )
        if trusted:
            candidate = self._orchestration.find_recoverable_task()
            if candidate is None:
                return None
            task_id = str(candidate.id)
            task = self._repository.get_task(task_id)
            if task is None or task.current_attempt_id is None:
                return None
            attempt_id = str(task.current_attempt_id)
            attempts = self._repository.get_attempts(task_id)
            attempt = next((item for item in attempts if str(item.id) == attempt_id), None)
            if attempt is None:
                return None
            context_builder = getattr(self, "_context_builder", None)
            if not callable(context_builder):
                raise HarnessWorkerError("Trusted recovery context_builder is not configured.")
            # Rebuild the same verified project context used by normal dispatch.
            events = self._repository.list_events(task_id)
            try:
                context_result = self._invoke_context_builder(task, events)
            except Exception as exc:
                raise HarnessWorkerError(
                    "Recovery context preparation failed; the existing execution "
                    "was not reattached or redispatched."
                ) from exc
            if task.request.project_id is not None and getattr(context_result, "project_id", None) != task.request.project_id:
                raise HarnessWorkerError("Recovery context project identity does not match task.")
            if task.request.checkout_id is not None and getattr(context_result, "checkout_location_id", None) != task.request.checkout_id:
                raise HarnessWorkerError("Recovery context checkout identity does not match task.")
            auth_context = self._build_auth_context(task, attempt, context_result)
            decision = evaluate_authorization(getattr(self, "_authorization_evaluator", None), auth_context)
            if decision.outcome not in (AuthorizationOutcome.SATISFIED, AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL):
                raise HarnessWorkerError("Recovery blocked: current authorization is not satisfied.")
            valid, reason = verify_recovery_authorization(
                events,
                requirements=task.request.authorization_requirements,
                policy_context_fingerprint=auth_context.policy_context_fingerprint,
            )
            if not valid:
                raise HarnessWorkerError(
                    f"Execution could not be safely reattached: {reason}"
                )
            if decision.outcome == AuthorizationOutcome.REQUIRES_HUMAN_APPROVAL:
                approved, reason = verify_approval_for_dispatch(
                    events,
                    requirements=task.request.authorization_requirements,
                    policy_context_fingerprint=auth_context.policy_context_fingerprint,
                )
                if not approved:
                    raise HarnessWorkerError(f"Recovery blocked: human approval is invalid: {reason}")
            lease = self._orchestration.claim_recoverable_task(
                worker_id=self._worker_id,
                lease_seconds=self._lease_seconds,
                task_id=task_id,
                expected_attempt_id=attempt_id,
                expected_task_version=task.version,
                expected_requirements=task.request.authorization_requirements,
                policy_context_fingerprint=auth_context.policy_context_fingerprint,
                authorization_decision=decision,
            )
        else:
            # Explicitly retained low-level path for custom, non-runtime workers.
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
            harness_id = attempt.harness_id
            if not isinstance(harness_id, str) or not harness_id.strip():
                raise HarnessWorkerError(
                    "Recovered attempt has no persisted harness assignment."
                )
            recovery_capabilities = self._executions.recovery_capabilities(
                harness_id
            )

            terminal_statuses = {
                "succeeded", "failed", "cancelled", "interrupted"
            }

            if attempt.status.value in terminal_statuses:
                if (
                    ExecutionRecoveryCapability.TERMINAL_STATE_RECONCILIATION
                    not in recovery_capabilities
                ):
                    raise HarnessWorkerError(
                        f"Harness '{harness_id}' does not declare terminal-state "
                        "reconciliation; manual reconciliation is required."
                    )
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
                    metadata.get("dispatch_state") != "started"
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
                    self._finish_native_session_affinity(task_id, attempt_id)
                except Exception as finalize_exc:
                    raise HarnessWorkerError(
                        "Terminal recovery finalization failed; reconciliation "
                        "evidence and the recovery lease were preserved."
                    ) from finalize_exc

                return None

            if attempt.status.value != "running":
                raise HarnessWorkerError(
                    f"Recovered attempt status '{attempt.status.value}' is not "
                    "eligible for live process reattachment."
                )
            if (
                ExecutionRecoveryCapability.LIVE_PROCESS_REATTACHMENT
                not in recovery_capabilities
            ):
                raise HarnessWorkerError(
                    f"Harness '{harness_id}' does not declare live process "
                    "reattachment; manual reconciliation is required."
                )
            restore_existing = getattr(self._executions, "restore_existing", None)
            supports_restoration = getattr(self._executions, "supports_adapter_restoration", None)
            restore_required = (
                supports_restoration(harness_id)
                if callable(supports_restoration)
                else callable(restore_existing)
            )
            detached_supervisor = (
                metadata.get("native_dispatch_mode") == "detached_windows_supervisor"
            )
            if detached_supervisor:
                # Detached executions are identified by their authenticated
                # supervisor endpoint, not by the worker-owned native process
                # manifest fields used by the legacy in-process adapters.
                supervisor_pid = metadata.get("supervisor_pid")
                supervisor_identity_complete = (
                    isinstance(metadata.get("supervisor_root_id"), str)
                    and bool(metadata["supervisor_root_id"].strip())
                    and isinstance(metadata.get("supervisor_endpoint_id"), str)
                    and len(metadata["supervisor_endpoint_id"]) == 32
                    and all(ch in "0123456789abcdef" for ch in metadata["supervisor_endpoint_id"])
                    and isinstance(supervisor_pid, str)
                    and supervisor_pid.isascii()
                    and supervisor_pid.isdigit()
                    and int(supervisor_pid) > 0
                    and (harness_id != "omp" or bool(metadata.get("native_session_id")))
                )
                if not restore_required:
                    raise HarnessWorkerError(
                        "Detached supervisor recovery requires explicit adapter restoration."
                    )
            else:
                supervisor_identity_complete = all(
                    isinstance(metadata.get(key), str) and bool(metadata[key].strip())
                    for key in (
                        "native_process_id", "native_manifest_path", "native_session_id",
                    )
                )
            if (
                metadata.get("dispatch_state") != "started"
                or not isinstance(metadata.get("harness_execution_id"), str)
                or not metadata["harness_execution_id"].strip()
                or not supervisor_identity_complete
                or attempt.started_at is None
            ):
                raise HarnessWorkerError(
                    "Persisted execution identity is incomplete or "
                    "ineligible for automatic recovery."
                )
            if restore_required:
                if not callable(restore_existing):
                    raise HarnessWorkerError("Execution coordinator cannot restore the configured adapter.")
                # Rebuild the same task-scoped request, then ask the adapter to
                # authenticate and restore its in-memory record around the existing
                # supervisor. This path must never call start() or launch a process.
                if events is None:
                    events = self._repository.list_events(task_id)
                if context_result is None:
                    context_builder = getattr(self, "_context_builder", None)
                    if not callable(context_builder):
                        raise HarnessWorkerError(
                            "Live supervisor recovery requires the trusted context builder."
                        )
                    context_result = self._invoke_context_builder(task, events)
                    if task.request.project_id is not None and getattr(context_result, "project_id", None) != task.request.project_id:
                        raise HarnessWorkerError("Recovery context project identity does not match task.")
                    if task.request.checkout_id is not None and getattr(context_result, "checkout_location_id", None) != task.request.checkout_id:
                        raise HarnessWorkerError("Recovery context checkout identity does not match task.")
                request = self._invoke_request_factory(task, attempt, context_result, events)
                if not isinstance(request, HarnessExecutionRequest):
                    raise HarnessWorkerError("Recovery request factory returned an invalid request.")
                if request.task_id != task_id or request.attempt_id != attempt_id:
                    raise HarnessWorkerError("Recovery request factory changed task/attempt identity.")
                request_metadata = dict(request.metadata or {})
                request_metadata["harness_id"] = harness_id
                persisted_session = metadata.get("native_session_id")
                if isinstance(persisted_session, str) and persisted_session:
                    request_metadata["native_session_id"] = persisted_session
                request = replace(request, metadata=request_metadata)
                execution = restore_existing(
                    request, actor=f"recovery:{self._worker_id}",
                )
            else:
                # Compatibility for custom low-level coordinators predating the
                # authenticated adapter restoration contract.
                execution = HarnessExecution(
                    execution_id=str(metadata["harness_execution_id"]),
                    harness_id=harness_id,
                    task_id=task_id,
                    attempt_id=attempt_id,
                    status="running",
                    started_at=attempt.started_at,
                    native_session_id=str(metadata["native_session_id"]),
                    metadata={},
                )

            # First poll occurs only after authenticated restoration when the
            # configured adapter supports the detached-supervisor contract.
            result = self._executions.poll(
                task_id,
                attempt_id,
                actor=f"recovery:{self._worker_id}",
            )

            recovered_metadata = {
                **dict(getattr(execution, "metadata", {}) or {}),
                "recovered": "true",
            }
            if not detached_supervisor:
                recovered_metadata.update({
                    "process_id": str(metadata["native_process_id"]),
                    "manifest_path": str(metadata["native_manifest_path"]),
                    "event_log_path": str(metadata.get("native_event_log_path", "")),
                })
            recovered_session_id = metadata.get("native_session_id")
            if not isinstance(recovered_session_id, str) or not recovered_session_id:
                recovered_session_id = getattr(execution, "native_session_id", None)
            execution = replace(
                execution,
                status=str(result.status),
                started_at=attempt.started_at,
                native_session_id=(
                    str(recovered_session_id) if recovered_session_id else None
                ),
                metadata=recovered_metadata,
            )

            return self._remember_session(HarnessWorkerSession(
                lease=lease,
                task_id=task_id,
                attempt_id=attempt_id,
                execution=execution,
            ))

        except HarnessWorkerError:
            # Capability and identity failures are actionable; preserve their
            # exact classification while retaining the recovery lease.
            raise
        except Exception as exc:
            # A failed reattachment is not proof that the native execution is
            # permanently unrecoverable. Preserve evidence and never redispatch.
            raise HarnessWorkerError(
                f"Existing {attempt.harness_id if attempt else 'harness'} "
                "execution could not be safely reattached or reconciled. "
                "No redispatch was attempted. The execution evidence was "
                "preserved so a later recovery attempt can retry. The "
                "recovery lease remains retained."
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
        retried = self._retry_terminal_acknowledgement(session)
        if retried is not None:
            return session, retried
        renewed = self.heartbeat(session)

        # The independent WorkerService drives this poll method directly.
        # Deliver pending cancellation before polling so cancellation does not
        # depend on a separate caller invoking checkpoint().
        control_reader = getattr(
            self._orchestration, "get_pending_worker_control", None
        )
        pending_before_poll = None
        if callable(control_reader):
            try:
                pending_before_poll = control_reader(renewed.lease)
            except Exception as exc:
                raise HarnessWorkerError(
                    "Unable to read pending worker control before native polling."
                ) from exc

        if pending_before_poll is not None:
            action = getattr(pending_before_poll, "action", None)
            if action not in ("pause", "cancel"):
                raise HarnessWorkerError(
                    "Worker received an unsupported control action."
                )
            if action == "cancel":
                try:
                    # Repeated requests are intentional: native cancellation
                    # must remain requested until terminal state is observed.
                    self._executions.cancel(
                        renewed.task_id,
                        renewed.attempt_id,
                    )
                except Exception as exc:
                    raise HarnessWorkerError(
                        "Native cancellation request failed; control remains pending."
                    ) from exc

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
                pending = (
                    control_reader(renewed.lease)
                    if callable(control_reader) else None
                )
            except Exception as exc:
                raise HarnessWorkerError(
                    "Unable to verify task controls before finalization."
                ) from exc

            self._persist_terminal_ack_intent(renewed)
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
                # A detached supervisor can be independently reconciled by the
                # startup recovery path before this worker's first terminal poll.
                # In that case PostgreSQL may already contain the terminal
                # attempt and finalized task. Re-finalizing through the expired
                # worker lease is invalid; continue directly to durable ACK.
                if not self._task_attempt_is_finalized(
                    renewed.task_id, renewed.attempt_id,
                ):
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

            self._terminal_ack_pending.add((renewed.task_id, renewed.attempt_id))
            self._finish_terminal_affinity_once(renewed)
            self._acknowledge_terminal_supervisor(renewed)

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
        retried = self._retry_terminal_acknowledgement(session)
        if retried is not None:
            return session, {
                "action": "terminal_ack_retry",
                "acknowledged": True,
                "execution_status": getattr(retried, "status", None),
            }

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

        self._persist_terminal_ack_intent(renewed)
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

        self._terminal_ack_pending.add((renewed.task_id, renewed.attempt_id))
        self._finish_terminal_affinity_once(renewed)
        self._acknowledge_terminal_supervisor(renewed)
        self._forget_session(renewed)
        return renewed, {
            "action": action,
            "acknowledged": True,
            "task_status": getattr(
                acknowledged, "value", str(acknowledged)
            ),
            "execution_status": normalized,
        }

    def _retry_terminal_acknowledgement(
        self, session: HarnessWorkerSession
    ) -> Any | None:
        """Retry post-finalization work without renewing an already released lease."""
        pending = getattr(self, "_terminal_ack_pending", set())
        key = (session.task_id, session.attempt_id)
        if key not in pending:
            return None
        try:
            result = self._executions.poll(
                session.task_id, session.attempt_id, actor=self._worker_id,
            )
        except Exception as exc:
            raise HarnessWorkerError(
                "Terminal ACK retry could not refresh the persisted harness result "
                f"({type(exc).__name__}); retain the execution for reconciliation."
            ) from exc
        try:
            self._finish_terminal_affinity_once(session)
        except Exception as exc:
            raise HarnessWorkerError(
                "Terminal ACK retry could not finalize native session affinity "
                f"({type(exc).__name__}); retain the execution for reconciliation."
            ) from exc
        try:
            self._acknowledge_terminal_supervisor(session)
        except Exception as exc:
            detail = (
                " ".join(str(exc).split())[:360]
                if isinstance(exc, HarnessWorkerError)
                else type(exc).__name__
            )
            raise HarnessWorkerError(
                "Task finalization is durable but supervisor acknowledgement remains "
                f"pending: {detail}"
            ) from exc
        self._forget_session(session)
        return result

    def _finish_terminal_affinity_once(
        self, session: HarnessWorkerSession
    ) -> None:
        key = (session.task_id, session.attempt_id)
        finished = getattr(self, "_terminal_affinity_finished", None)
        if finished is None:
            finished = set()
            self._terminal_affinity_finished = finished
        if key not in finished:
            self._finish_native_session_affinity(
                session.task_id, session.attempt_id
            )
            finished.add(key)

    def _task_attempt_is_finalized(self, task_id: str, attempt_id: str) -> bool:
        """Return true only when PostgreSQL already records this current terminal attempt."""
        task_reader = getattr(self._repository, "get_task", None)
        attempts_reader = getattr(self._repository, "get_attempts", None)
        if not callable(task_reader) or not callable(attempts_reader):
            return False
        task = task_reader(task_id)
        if task is None or str(getattr(task, "current_attempt_id", "")) != str(attempt_id):
            return False
        if getattr(task, "status", None) not in {
            TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED,
            TaskStatus.WAITING,
        }:
            return False
        attempts = attempts_reader(task_id)
        attempt = next(
            (item for item in attempts if str(getattr(item, "id", "")) == str(attempt_id)),
            None,
        )
        return attempt is not None and getattr(attempt, "status", None) in {
            AttemptStatus.SUCCEEDED, AttemptStatus.FAILED,
            AttemptStatus.CANCELLED, AttemptStatus.INTERRUPTED,
        }

    def _persist_terminal_ack_intent(self, session: HarnessWorkerSession) -> None:
        """Durably record detached reconnect identity before task finalization."""
        required = getattr(self._executions, "supervisor_ack_required", None)
        if not callable(required) or not required(session.task_id, session.attempt_id):
            return
        outbox = getattr(self, "_supervisor_ack_outbox", None)
        if outbox is None:
            raise HarnessWorkerError(
                "Detached supervisor ACK requires the PostgreSQL durable outbox."
            )
        try:
            outbox.record_pending(task_id=session.task_id, attempt_id=session.attempt_id)
        except Exception as exc:
            raise HarnessWorkerError(
                "Detached supervisor reconnect identity could not be persisted; "
                "task finalization and remote ACK were withheld."
            ) from exc

    def _acknowledge_terminal_supervisor(
        self, session: HarnessWorkerSession
    ) -> None:
        """Acknowledge detached capture only after task/lease finalization."""
        acknowledge = getattr(self._executions, "acknowledge_terminal", None)
        if not callable(acknowledge):
            getattr(self, "_terminal_ack_pending", set()).discard(
                (session.task_id, session.attempt_id)
            )
            getattr(self, "_terminal_affinity_finished", set()).discard(
                (session.task_id, session.attempt_id)
            )
            return
        try:
            acknowledge(session.task_id, session.attempt_id)
        except Exception as exc:
            # The supervisor commits its authenticated journal/capture ACK to
            # PostgreSQL before replying. If the pipe response is lost after
            # that commit, confirm the durable evidence rather than retrying an
            # ACK against a supervisor that has already shut down.
            evidence = getattr(self, "_supervisor_reconciliation", None)
            confirmed = False
            if evidence is not None:
                try:
                    confirmed = evidence.has_terminal_ack(
                        execution_id=session.execution_id,
                        task_id=session.task_id,
                        attempt_id=session.attempt_id,
                    )
                except Exception:
                    confirmed = False
            if not confirmed:
                # The execution coordinator exposes only a bounded diagnostic
                # from the authenticated supervisor ACK protocol. Preserve it
                # here so startup/IPC persistence failures can be distinguished
                # without forwarding arbitrary exception representations.
                detail = " ".join(str(exc).split())[:220]
                safe_detail = (
                    f": {detail}"
                    if isinstance(exc, Exception)
                    and detail.startswith("Supervisor terminal acknowledgement failed:")
                    else ""
                )
                raise HarnessWorkerError(
                    "Remote supervisor ACK failed "
                    f"({type(exc).__name__}){safe_detail}; "
                    "no durable supervisor ACK evidence exists."
                ) from exc
        outbox = getattr(self, "_supervisor_ack_outbox", None)
        if outbox is not None:
            try:
                marked = outbox.mark_acknowledged(session.execution_id)
            except Exception as exc:
                raise HarnessWorkerError(
                    "Remote supervisor ACK succeeded but the durable outbox update failed "
                    f"({type(exc).__name__}); retry the idempotent ACK."
                ) from exc
            if marked is not True:
                raise HarnessWorkerError(
                    "Remote supervisor ACK succeeded but its durable outbox record "
                    "could not be marked acknowledged."
                )
        getattr(self, "_terminal_ack_pending", set()).discard(
            (session.task_id, session.attempt_id)
        )
        getattr(self, "_terminal_affinity_finished", set()).discard(
            (session.task_id, session.attempt_id)
        )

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
        """Forget a session only if it is still the currently registered object."""
        key = (session.task_id, session.attempt_id)
        if self._active_sessions.get(key) is session:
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
