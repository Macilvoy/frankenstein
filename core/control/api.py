from __future__ import annotations

from dataclasses import fields, is_dataclass
from datetime import datetime
from pathlib import Path, PurePath
from types import MappingProxyType
import re
from uuid import UUID, uuid4
from typing import Any, Callable, Mapping

from core.application import ApplicationRuntime
from core.control.contracts import ControlCommand, ControlError, ControlOperation, ControlResult
from core.control.store import ControlOperationConflict, ControlOperationNotFound, PostgresControlStore
from core.control.recovery import ControlOperationReconciler
from core.policies.authorization import is_sensitive_field_name, validate_approver_identity
from core.orchestrator.models import TaskRequest, TaskStatus
from core.orchestrator.planning_config import load_planning_configuration
from core.orchestrator.task_analysis import (
    ApprovedTaskAnalysis, ExplicitTaskAnalyzer, TaskAnalysis, TaskEvidence,
)


Authorizer = Callable[[ControlCommand], bool]


class _TaskVersionConflict(RuntimeError):
    """A task changed after the operator's versioned snapshot."""



class ControlApi:
    """Transport-neutral dispatcher over shared ApplicationRuntime services.

    This class owns command validation and result normalization only. Domain
    state transitions remain in the application and subsystem services.
    """

    __slots__ = ("application", "authorizer", "operation_store", "operation_reconciler", "worker_status_provider", "_handlers", "_sealed")

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_sealed", False):
            raise AttributeError("ControlApi configuration is immutable after construction.")
        object.__setattr__(self, name, value)

    _MUTATING = frozenset({
        "services.start",
        "services.stop",
        "services.recover",
        "integrations.install",
        "tasks.approve",
        "tasks.reject",
        "tasks.submit",
        "tasks.prepare",
        "tasks.cancel",
    })
    _CONFIRMATION_REQUIRED = _MUTATING | frozenset({
        "operations.cancel",
        "operations.reconcile",
        "tasks.approve",
        "tasks.reject",
    })

    def __init__(
        self,
        application: ApplicationRuntime,
        *,
        authorizer: Authorizer | None = None,
        operation_store: PostgresControlStore | None = None,
        operation_reconciler: ControlOperationReconciler | None = None,
        worker_status_provider: Callable[[str], Any] | None = None,
    ) -> None:
        if application is None:
            raise ValueError("An application runtime is required.")
        self.application = application
        self.authorizer = authorizer
        if operation_store is not None and not isinstance(operation_store, PostgresControlStore):
            raise TypeError("operation_store must be a PostgresControlStore.")
        self.operation_store = operation_store
        if operation_reconciler is not None and not isinstance(operation_reconciler, ControlOperationReconciler):
            raise TypeError("operation_reconciler must be a ControlOperationReconciler.")
        if operation_reconciler is not None and operation_store is not operation_reconciler.store:
            raise ValueError("The operation reconciler must use the configured operation store.")
        self.operation_reconciler = operation_reconciler
        if worker_status_provider is not None and not callable(worker_status_provider):
            raise TypeError("worker_status_provider must be callable or None.")
        self.worker_status_provider = worker_status_provider
        self._handlers = MappingProxyType({
            "environment.inspect": self._environment_inspect,
            "tasks.list": self._tasks_list,
            "tasks.get": self._tasks_get,
            "tasks.submit": self._tasks_submit,
            "tasks.prepare": self._tasks_prepare,
            "tasks.cancel": self._tasks_cancel,
            "tasks.results": self._tasks_results,
            "tasks.artifacts.list": self._tasks_artifacts_list,
            "tasks.approvals.list": self._tasks_approvals_list,
            "tasks.approve": self._tasks_approve,
            "tasks.reject": self._tasks_reject,
            "tasks.progress": self._tasks_progress,
            "tasks.events": self._tasks_events,
            "capabilities.discover": self._capabilities_discover,
            "evaluation.experiments.list": self._evaluation_experiments_list,
            "evaluation.experiments.get": self._evaluation_experiment_get,
            "projects.list": self._projects_list,
            "projects.get": self._projects_get,
            "workers.status": self._workers_status,
            "environment.plan_installation": self._environment_plan,
            "services.list": self._services_list,
            "services.inspect": self._services_inspect,
            "services.start": self._services_start,
            "services.stop": self._services_stop,
            "services.recover": self._services_recover,
            "integrations.install": self._integrations_install,
            "operations.get": self._operations_get,
            "operations.list": self._operations_list,
            "operations.events": self._operations_events,
            "operations.reconnect": self._operations_reconnect,
            "operations.reconcile": self._operations_reconcile,
            "operations.cancel": self._operations_cancel,
        })
        self._sealed = True

    def dispatch(self, command: ControlCommand) -> ControlResult:
        return self._dispatch(command, authorization_checked=False)

    def _authorize(self, command: ControlCommand) -> ControlResult | None:
        requires_authorization = (
            command.name in self._MUTATING
            or command.name == "tasks.approvals.list"
            or command.name.startswith("operations.")
            or self.authorizer is not None
        )
        if not requires_authorization:
            return None
        if command.name in self._CONFIRMATION_REQUIRED and command.confirmed is not True:
            return self._failure(command, "confirmation_required", "Explicit confirmation is required for this state-changing command.")
        if self.authorizer is None:
            return self._failure(command, "forbidden", "A configured authorization policy is required.")
        try:
            allowed = self.authorizer(command)
        except Exception:
            return self._failure(command, "authorization_error", "Command authorization could not be evaluated.")
        if allowed is not True:
            return self._failure(command, "forbidden", "The command is not authorized.")
        return None

    def _dispatch(
        self, command: ControlCommand, *, authorization_checked: bool,
    ) -> ControlResult:
        if not isinstance(command, ControlCommand):
            raise TypeError("dispatch requires a ControlCommand.")
        handler = self._handlers.get(command.name)
        if handler is None:
            return self._failure(command, "unknown_command", "The requested command is not supported.")

        if not authorization_checked:
            denied = self._authorize(command)
            if denied is not None:
                return denied

        try:
            if command.name in {"tasks.approve", "tasks.reject", "tasks.submit", "tasks.prepare", "tasks.cancel"}:
                data = handler(command.payload, actor=command.actor)
            else:
                data = handler(command.payload)
            failed_operation = data.get("operation")
            if isinstance(failed_operation, Mapping) and failed_operation.get("success") is False:
                return ControlResult(
                    command.command_id,
                    False,
                    data=data,
                    error=ControlError(
                        "operation_failed",
                        "The requested operation did not complete successfully.",
                    ),
                )
            integration_results = data.get("results")
            if isinstance(integration_results, list) and any(
                isinstance(item, Mapping) and item.get("success") is False
                for item in integration_results
            ):
                return ControlResult(
                    command.command_id,
                    False,
                    data=data,
                    error=ControlError(
                        "operation_failed",
                        "One or more requested integrations could not be installed.",
                    ),
                )
            return ControlResult(command.command_id, True, data=data)
        except _TaskVersionConflict:
            return self._failure(command, "task_conflict", "The task changed since it was loaded. Refresh it and review the current state before retrying.")
        except ControlOperationNotFound:
            return self._failure(command, "not_found", "The control operation was not found.")
        except ControlOperationConflict:
            return self._failure(command, "operation_conflict", "The control operation changed or cannot be reconciled in its current state.")
        except PermissionError:
            return self._failure(command, "forbidden", "The operation is not permitted.")
        except KeyError:
            return self._failure(command, "not_found", "A referenced resource was not found.")
        except (TypeError, ValueError):
            return self._failure(command, "invalid_request", "The command payload is invalid.")
        except RuntimeError:
            return self._failure(command, "operation_failed", "The application could not complete the operation.")
        except Exception:
            return self._failure(command, "internal_error", "The application encountered an unexpected error.")

    def _tracked_request_context(self, command: ControlCommand) -> dict[str, Any]:
        """Extract stable selectors, snapshotting default integration targets."""
        payload = command.payload
        if command.name in {"services.start", "services.stop"}:
            self._only(payload, {"identifier"})
            return {"identifier": self._identifier(payload)}
        if command.name == "services.recover":
            self._only(payload, {"identifier", "max_attempts"})
            identifier = self._identifier(payload)
            attempts = payload.get("max_attempts", 2)
            if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 3:
                raise ValueError("max_attempts must be an integer between 1 and 3.")
            return {"identifier": identifier}
        if command.name == "integrations.install":
            self._only(payload, {"integrations", "offline", "wheelhouse"})
            identifiers = self._identifiers(payload)
            if identifiers is None:
                environment = getattr(self.application, "environment", self.application)
                list_integrations = getattr(environment, "list_integrations", None)
                if not callable(list_integrations):
                    raise ValueError("The default integration target set cannot be resolved.")
                identifiers = tuple(
                    spec.identifier for spec in list_integrations()
                    if spec.default_install
                )
            if not identifiers:
                raise ValueError("Tracked integration installation requires at least one selector.")
            validated = self._identifiers({"integrations": identifiers})
            return {"integrations": list(validated)}
        raise ValueError("Unsupported tracked operation type.")

    def dispatch_tracked(
        self, command: ControlCommand, *, operation_id: str,
    ) -> ControlResult:
        """Execute one authorized mutation under a durable per-operation lock.

        The same exclusive lock is used by reconciliation. It prevents a second
        worker from inspecting or resolving an operation while its original
        command is still executing, and prevents concurrent duplicate dispatch.
        """
        if not isinstance(command, ControlCommand):
            raise TypeError("dispatch_tracked requires a ControlCommand.")
        if command.name not in self._MUTATING:
            return self._failure(
                command, "invalid_request",
                "Only mutating commands can use durable operation dispatch.",
            )
        denied = self._authorize(command)
        if denied is not None:
            return denied
        try:
            request_context = self._tracked_request_context(command)
            operation = ControlOperation(
                operation_id=operation_id, operation_type=command.name,
                state="queued", submitted_at=command.submitted_at,
                request_context=request_context,
            )
            dispatch_command = command
            if command.name == "integrations.install":
                # Execute the exact target set persisted for recovery. Resolving
                # defaults again inside the Environment Manager could otherwise
                # make the durable request context disagree with the side effect.
                dispatch_payload = dict(command.payload)
                dispatch_payload["integrations"] = list(
                    operation.request_context["integrations"]
                )
                dispatch_command = ControlCommand(
                    command_id=command.command_id,
                    name=command.name,
                    actor=command.actor,
                    payload=dispatch_payload,
                    submitted_at=command.submitted_at,
                    confirmed=command.confirmed,
                )
        except (TypeError, ValueError):
            return self._failure(command, "invalid_request", "The operation identifier or request is invalid.")
        try:
            store = self._operation_store()
            with store.operation_exclusive_lock(operation_id):
                try:
                    store.get_operation(operation_id)
                except ControlOperationNotFound:
                    pass
                else:
                    return self._failure(
                        command, "operation_conflict",
                        "The operation identifier has already been used; inspect its persisted status before taking further action.",
                    )
                running = store.create_running_operation(
                    operation,
                    queued_event_id=f"evt-{uuid4().hex}",
                    running_event_id=f"evt-{uuid4().hex}",
                )
                result = self._dispatch(dispatch_command, authorization_checked=True)
                if result.success:
                    terminal = store.transition_operation(
                        operation_id, target_state="succeeded",
                        event_id=f"evt-{uuid4().hex}", result=result.data,
                        expected_version=running.version,
                    )
                else:
                    terminal = store.transition_operation(
                        operation_id, target_state="failed",
                        event_id=f"evt-{uuid4().hex}",
                        error=result.error or ControlError("operation_failed", "The command did not complete successfully."),
                        expected_version=running.version,
                    )
                return ControlResult(
                    command.command_id, result.success,
                    data={"operation": self._plain(terminal), "result": self._plain(result.data)},
                    error=result.error,
                )
        except ControlOperationConflict:
            return self._failure(
                command, "operation_conflict",
                "Another worker is executing or reconciling this operation.",
            )
        except Exception:
            return self._failure(command, "operation_failed", "The durable operation could not be completed or recorded.")

    @staticmethod
    def _failure(command: ControlCommand, code: str, message: str) -> ControlResult:
        return ControlResult(
            command.command_id,
            False,
            error=ControlError(code=code, message=message),
        )

    @staticmethod
    def _only(payload: Mapping[str, Any], allowed: set[str]) -> None:
        if set(payload) - allowed:
            raise ValueError("Unexpected command payload fields.")

    @staticmethod
    def _identifier(payload: Mapping[str, Any]) -> str:
        value = payload.get("identifier")
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value):
            raise ValueError("A valid service identifier is required.")
        return value

    @staticmethod
    def _identifiers(payload: Mapping[str, Any]) -> tuple[str, ...] | None:
        value = payload.get("integrations")
        if value is None:
            return None
        if not isinstance(value, (list, tuple)) or any(
            not isinstance(item, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", item)
            for item in value
        ):
            raise ValueError("integrations must be a list of trimmed identifiers.")
        if len({item.casefold() for item in value}) != len(value):
            raise ValueError("integrations must not contain duplicates.")
        return tuple(value)

    @staticmethod
    def _plain(value: Any) -> Any:
        if is_dataclass(value):
            return ControlApi._plain({
                item.name: getattr(value, item.name)
                for item in fields(value)
            })
        if isinstance(value, (set, frozenset)):
            return [ControlApi._plain(item) for item in sorted(value, key=str)]
        if isinstance(value, tuple):
            return [ControlApi._plain(item) for item in value]
        if isinstance(value, list):
            return [ControlApi._plain(item) for item in value]
        if isinstance(value, Mapping):
            redacted_fields = {
                "environment_path",
                "interpreter_path",
                "executable_path",
                "data_path",
                "wheelhouse",
                "path",
                "dir",
                "directory",
                "cwd",
                "working_directory",
            }
            normalized = {}
            for key, item in value.items():
                normalized_key = str(key).strip().lower().replace("-", "_").replace(".", "_")
                is_path_field = (
                    normalized_key in redacted_fields
                    or normalized_key.endswith(("_path", "_directory", "_dir"))
                )
                if (
                    is_sensitive_field_name(normalized_key)
                    or is_path_field
                ) and item is not None:
                    normalized[key] = "[redacted]"
                elif normalized_key == "diagnostic" and item:
                    normalized[key] = "Diagnostic details withheld by the Control API."
                else:
                    normalized[key] = ControlApi._plain(item)
            return normalized
        if isinstance(value, UUID):
            return str(value)
        if isinstance(value, PurePath):
            return "[redacted]"
        if isinstance(value, datetime):
            return value.isoformat()
        return value

    def _task_service(self):
        service = getattr(self.application, "orchestration", None)
        if service is None:
            raise RuntimeError("Task orchestration is not configured.")
        return service

    @staticmethod
    def _task_id(payload: Mapping[str, Any]) -> str:
        value = payload.get("task_id")
        if (
            not isinstance(value, str) or not value.strip()
            or value != value.strip() or len(value) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("A valid task_id is required.")
        return value

    def _tasks_list(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"limit", "status"})
        limit = payload.get("limit", 100)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        raw_status = payload.get("status")
        try:
            status = TaskStatus(raw_status) if raw_status is not None else None
        except (TypeError, ValueError) as exc:
            raise ValueError("status is not a supported task state.") from exc
        return {"tasks": self._plain(
            self._task_service().list_tasks(limit=limit, status=status)
        )}

    def _tasks_submit(self, payload: Mapping[str, Any], *, actor: str) -> dict:
        self._only(payload, {
            "request", "intended_outcome", "explicit_requirements",
            "acceptance_criteria", "user_constraints", "authorization_requirements",
            "project_id", "checkout_id",
        })
        def strings(name: str) -> tuple[str, ...]:
            value = payload.get(name, ())
            if not isinstance(value, (list, tuple)) or any(
                not isinstance(item, str) or not item.strip() for item in value
            ):
                raise ValueError(f"{name} must be an array of non-empty strings.")
            return tuple(value)
        request_text = payload.get("request")
        if not isinstance(request_text, str) or not request_text.strip():
            raise ValueError("request must be a non-empty string.")
        intended_outcome = payload.get("intended_outcome", "")
        if not isinstance(intended_outcome, str):
            raise ValueError("intended_outcome must be a string.")
        for name in ("project_id", "checkout_id"):
            value = payload.get(name)
            if value is not None and not isinstance(value, str):
                raise ValueError(f"{name} must be a string or null.")
        request = TaskRequest(
            request=request_text,
            intended_outcome=intended_outcome,
            explicit_requirements=strings("explicit_requirements"),
            acceptance_criteria=strings("acceptance_criteria"),
            user_constraints=strings("user_constraints"),
            authorization_requirements=strings("authorization_requirements"),
            project_id=payload.get("project_id"),
            checkout_id=payload.get("checkout_id"),
        )
        task = self._task_service().create_task(request)
        return {"task": self._plain(task), "dispatched": False}

    def _tasks_prepare(self, payload: Mapping[str, Any], *, actor: str) -> dict:
        self._only(payload, {
            "task_id", "expected_version", "task_type",
            "required_capabilities", "acceptance_criteria",
        })
        version = payload.get("expected_version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ValueError("expected_version must be a non-negative integer.")
        task_type = payload.get("task_type")
        if task_type is not None and (not isinstance(task_type, str) or not task_type.strip()):
            raise ValueError("task_type must be a non-empty string when supplied.")
        def strings(name: str) -> tuple[str, ...]:
            value = payload.get(name, ())
            if not isinstance(value, (list, tuple)) or any(
                not isinstance(item, str) or not item.strip() for item in value
            ):
                raise ValueError(f"{name} must be an array of non-empty strings.")
            return tuple(value)
        capabilities = strings("required_capabilities")
        criteria = strings("acceptance_criteria")
        if len({item.casefold() for item in capabilities}) != len(capabilities):
            raise ValueError("required_capabilities must be unique.")
        approver = validate_approver_identity(actor)
        task_id = self._task_id(payload)
        task = self._task_service().get_task(task_id)
        if task.version != version:
            raise _TaskVersionConflict(
                f"Task version changed: expected {version}, found {task.version}."
            )
        if task.status not in {TaskStatus.CREATED, TaskStatus.PLANNING}:
            raise ValueError(
                "Task preparation requires CREATED or an approved PLANNING task; "
                f"found {task.status.value}."
            )
        roles, profiles, context_tokens = load_planning_configuration(
            Path(__file__).resolve().parents[2] / "config" / "orchestration-planning.json"
        )
        coordinator = self.application.create_task_preparation_coordinator(
            analyzer=ExplicitTaskAnalyzer(),
            routing_profiles=profiles,
            roles=roles,
            required_context_tokens=context_tokens,
        )
        if task.status == TaskStatus.CREATED:
            analyzed = coordinator.analyze(
                task_id, expected_version=task.version, actor=approver,
            )
            approved = coordinator.approve(
                task_id,
                analyzed.analysis,
                expected_version=analyzed.task.version,
                approved_by=approver,
                task_type=task_type,
                required_capabilities=capabilities,
                acceptance_criteria=criteria,
            )
            analysis = analyzed.analysis
            approval = approved.approval
            expected_version = approved.task.version
        else:
            history = []
            after_sequence = 0
            while True:
                page = self._task_service().list_task_events(
                    task_id, after_sequence=after_sequence, limit=1000,
                )
                history.extend(page)
                if len(page) < 1000:
                    break
                after_sequence = page[-1].sequence
            proposals = [event for event in history if event.event_type == "task_analysis.proposed"]
            approvals = [event for event in history if event.event_type == "task_analysis.approved"]
            if (
                len(proposals) != 1 or len(approvals) != 1
                or approvals[0].sequence <= proposals[0].sequence
            ):
                raise ValueError(
                    "PLANNING task must have exactly one ordered durable analysis proposal "
                    "and approval; ambiguous evidence cannot be resumed safely."
                )
            proposal = proposals[0].payload
            approval_event = approvals[0]
            approval_payload = approval_event.payload
            evidence_payload = proposal.get("evidence") if isinstance(proposal, Mapping) else None
            if not isinstance(evidence_payload, (list, tuple)):
                raise ValueError("Persisted task-analysis evidence excerpts are malformed.")
            try:
                analysis = TaskAnalysis(
                    suggested_task_type=proposal.get("suggested_task_type"),
                    suggested_capabilities=tuple(proposal.get("suggested_capabilities", ())),
                    acceptance_criteria=tuple(proposal.get("acceptance_criteria", ())),
                    evidence=tuple(TaskEvidence(**item) for item in evidence_payload),
                    confidence=proposal["confidence"],
                    analyzer_id=proposal["analyzer_id"],
                )
                approval = ApprovedTaskAnalysis(
                    task_type=approval_payload["task_type"],
                    required_capabilities=tuple(approval_payload["required_capabilities"]),
                    acceptance_criteria=tuple(approval_payload["acceptance_criteria"]),
                    approved_by=approval_event.actor,
                    analyzer_id=approval_payload["analyzer_id"],
                    request_fingerprint=approval_payload["request_fingerprint"],
                    analysis_fingerprint=approval_payload["analysis_fingerprint"],
                )
            except (KeyError, TypeError, ValueError) as exc:
                raise ValueError("Persisted task-analysis approval evidence is invalid.") from exc
            if (
                proposal.get("schema_version") != 1
                or approval_payload.get("schema_version") != 1
                or proposal.get("analysis_fingerprint") != approval.analysis_fingerprint
                or proposal.get("request_fingerprint") != approval.request_fingerprint
                or proposal.get("analyzer_id") != approval.analyzer_id
            ):
                raise ValueError("Persisted task-analysis fingerprints or schema versions do not match.")
            if (
                (task_type is not None and task_type != approval.task_type)
                or (capabilities and capabilities != approval.required_capabilities)
                or (criteria and criteria != approval.acceptance_criteria)
            ):
                raise ValueError("Resume options conflict with the persisted human approval.")
            expected_version = task.version
        submission = coordinator.prepare(
            task_id, analysis, approval,
            expected_version=expected_version, actor=approver,
        )
        return {
            "task": self._plain(submission.task),
            "plan": self._plain(submission.plan),
            "dispatched": False,
        }

    def _tasks_cancel(self, payload: Mapping[str, Any], *, actor: str) -> dict:
        self._only(payload, {"task_id", "expected_version", "reason"})
        version = payload.get("expected_version")
        reason = payload.get("reason")
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ValueError("expected_version must be a non-negative integer.")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-empty string.")
        try:
            task = self._task_service().transition_task(
                self._task_id(payload),
                TaskStatus.CANCELLED,
                expected_version=version,
                reason=reason,
                actor=actor,
            )
        except Exception as exc:
            if "version changed" in str(exc).casefold():
                raise _TaskVersionConflict("Task version changed during cancellation.") from exc
            raise
        return {"task": self._plain(task)}

    def _tasks_results(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"task_id"})
        return {"results": self._plain(
            self._task_service().get_task_results(self._task_id(payload))
        )}

    def _tasks_artifacts_list(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"task_id", "attempt_id"})
        attempt_id = payload.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id.strip():
            raise ValueError("attempt_id is required.")
        return {"artifacts": self._plain(
            self._task_service().list_task_artifacts(
                self._task_id(payload), attempt_id,
            )
        )}

    def _tasks_approvals_list(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"limit"})
        limit = payload.get("limit", 100)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        return {"approvals": self._plain(
            self._task_service().list_pending_approvals(limit=limit)
        )}

    def _tasks_approve(self, payload: Mapping[str, Any], *, actor: str) -> dict:
        self._only(payload, {
            "task_id", "expected_version", "requirements_covered",
            "policy_reference", "policy_context_fingerprint", "reason",
            "expected_policy_context_fingerprint",
        })
        requirements = payload.get("requirements_covered")
        if not isinstance(requirements, (list, tuple)) or any(not isinstance(item, str) or not item.strip() for item in requirements):
            raise ValueError("requirements_covered must be an array of non-empty strings.")
        version = payload.get("expected_version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ValueError("expected_version must be a non-negative integer.")
        if not isinstance(payload.get("policy_reference"), str) or not payload["policy_reference"].strip():
            raise ValueError("policy_reference is required.")
        fingerprint = payload.get("policy_context_fingerprint")
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise ValueError("policy_context_fingerprint must be a lowercase SHA-256 digest.")
        expected_fingerprint = payload.get("expected_policy_context_fingerprint")
        if expected_fingerprint is not None and expected_fingerprint != fingerprint:
            raise ValueError("expected_policy_context_fingerprint must match the submitted policy context.")
        if "reason" in payload and not isinstance(payload["reason"], str):
            raise ValueError("reason must be a string.")
        return {"task": self._plain(self._task_service().approve_task(
            self._task_id(payload),
            expected_version=payload.get("expected_version"),
            approver_id=actor,
            requirements_covered=tuple(requirements),
            policy_reference=payload.get("policy_reference"),
            policy_context_fingerprint=payload.get("policy_context_fingerprint"),
            reason=payload.get("reason", ""),
            expected_policy_context_fingerprint=payload.get("expected_policy_context_fingerprint"),
        ))}

    def _tasks_reject(self, payload: Mapping[str, Any], *, actor: str) -> dict:
        self._only(payload, {
            "task_id", "expected_version", "requirements_rejected",
            "policy_reference", "policy_context_fingerprint", "reason",
        })
        requirements = payload.get("requirements_rejected")
        if not isinstance(requirements, list) or any(not isinstance(item, str) or not item.strip() for item in requirements):
            raise ValueError("requirements_rejected must be an array of non-empty strings.")
        version = payload.get("expected_version")
        if isinstance(version, bool) or not isinstance(version, int) or version < 0:
            raise ValueError("expected_version must be a non-negative integer.")
        if not isinstance(payload.get("policy_reference"), str) or not payload["policy_reference"].strip():
            raise ValueError("policy_reference is required.")
        fingerprint = payload.get("policy_context_fingerprint")
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise ValueError("policy_context_fingerprint must be a lowercase SHA-256 digest.")
        if "reason" in payload and not isinstance(payload["reason"], str):
            raise ValueError("reason must be a string.")
        return {"task": self._plain(self._task_service().reject_task(
            self._task_id(payload),
            expected_version=payload.get("expected_version"),
            approver_id=actor,
            requirements_rejected=tuple(requirements),
            policy_reference=payload.get("policy_reference"),
            policy_context_fingerprint=payload.get("policy_context_fingerprint"),
            reason=payload.get("reason", ""),
        ))}

    def _tasks_get(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"task_id"})
        return {"task": self._plain(self._task_service().get_task(self._task_id(payload)))}

    def _tasks_progress(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"task_id", "event_limit"})
        limit = payload.get("event_limit", 50)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise ValueError("event_limit must be between 1 and 100.")
        return {"progress": self._plain(
            self._task_service().get_task_progress(self._task_id(payload), event_limit=limit)
        )}

    def _tasks_events(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"task_id", "after_sequence", "limit"})
        after = payload.get("after_sequence", 0)
        limit = payload.get("limit", 100)
        if isinstance(after, bool) or not isinstance(after, int) or after < 0:
            raise ValueError("after_sequence must be a non-negative integer.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("limit must be between 1 and 500.")
        return {"events": self._plain(
            self._task_service().list_task_events(
                self._task_id(payload), after_sequence=after, limit=limit,
            )
        )}

    def _workers_status(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"worker_id"})
        worker_id = payload.get("worker_id")
        if (
            not isinstance(worker_id, str) or not worker_id.strip()
            or worker_id != worker_id.strip() or len(worker_id) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in worker_id)
        ):
            raise ValueError("A valid worker_id is required.")
        if self.worker_status_provider is None:
            raise RuntimeError("Worker status provider is not configured.")
        return {"worker": self._plain(self.worker_status_provider(worker_id))}

    def _capabilities_discover(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, set())
        discover = getattr(self.application, "discover_capabilities", None)
        if not callable(discover):
            raise RuntimeError("Capability discovery is not configured.")
        return {"inventory": self._plain(discover())}

    def _evaluation_store(self):
        database = getattr(self.application, "database_runtime", None)
        if database is None:
            raise RuntimeError("Evaluation storage is not configured.")
        from core.evaluation.store import PostgresEvaluationStore
        return PostgresEvaluationStore(database)

    def _evaluation_experiments_list(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"limit"})
        limit = payload.get("limit", 100)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200.")
        return {"experiments": self._plain(
            self._evaluation_store().list_experiments(limit=limit)
        )}

    def _evaluation_experiment_get(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"experiment_id", "limit"})
        experiment_id = payload.get("experiment_id")
        if (
            not isinstance(experiment_id, str) or not experiment_id.strip()
            or experiment_id != experiment_id.strip() or len(experiment_id) > 128
        ):
            raise ValueError("A valid experiment_id is required.")
        limit = payload.get("limit", 500)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000.")
        store = self._evaluation_store()
        experiment = store.get_experiment(experiment_id)
        samples = store.list_samples(experiment_id, limit=limit)
        comparisons = []
        uncertainty = []
        from core.evaluation.statistics import paired_bootstrap_uncertainty
        for variant in experiment.comparison_variants:
            comparisons.append({
                "variant": variant,
                "comparison": store.compare_variants(
                    experiment_id, comparison_variant=variant, limit=limit,
                ),
            })
            uncertainty.append({
                "variant": variant,
                "report": paired_bootstrap_uncertainty(
                    samples,
                    baseline_variant=experiment.baseline_variant,
                    comparison_variant=variant,
                    experiment_id=experiment_id,
                    iterations=1000,
                ),
            })
        return {
            "experiment": self._plain(experiment),
            "runs": self._plain(store.list_runs(experiment_id, limit=min(limit, 500))),
            "samples": self._plain(samples),
            "quality_reviews": self._plain(
                store.list_quality_reviews(experiment_id, limit=min(limit, 500))
            ),
            "decisions": self._plain(
                store.list_decisions(experiment_id, limit=min(limit, 500))
            ),
            "promotions": self._plain(
                store.list_promotions(experiment_id, limit=min(limit, 500))
            ),
            "comparisons": self._plain(comparisons),
            "uncertainty": self._plain(uncertainty),
        }

    def _project_registry(self):
        registry = getattr(self.application, "location_registry", None)
        if registry is None:
            raise RuntimeError("Project registry is not configured.")
        return registry

    def _projects_list(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, set())
        return {"projects": self._plain(self._project_registry().list_projects())}

    def _projects_get(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"project_id"})
        project_id = payload.get("project_id")
        if (
            not isinstance(project_id, str) or not project_id.strip()
            or project_id != project_id.strip() or len(project_id) > 64
        ):
            raise ValueError("A valid project_id is required.")
        return {"project": self._plain(self._project_registry().get(project_id))}

    def _environment_inspect(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, set())
        return self._plain(self.application.inspect_environment())

    def _environment_plan(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"integrations"})
        identifiers = self._identifiers(payload)
        planner = getattr(self.application, "plan_environment_installation", None)
        if not callable(planner):
            raise RuntimeError("Environment planning is not configured.")
        return {"plan": self._plain(planner(identifiers))}

    def _services_list(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, set())
        return {"services": self._plain(self.application.list_managed_services())}

    def _services_inspect(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"identifier"})
        return {"service": self._plain(
            self.application.inspect_managed_service(self._identifier(payload))
        )}

    def _services_start(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"identifier"})
        result, inspection = self.application.start_managed_service(self._identifier(payload))
        return {"operation": self._plain(result), "service": self._plain(inspection)}

    def _services_stop(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"identifier"})
        result, inspection = self.application.stop_managed_service(self._identifier(payload))
        return {"operation": self._plain(result), "service": self._plain(inspection)}

    def _services_recover(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"identifier", "max_attempts"})
        attempts = payload.get("max_attempts", 2)
        if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 3:
            raise ValueError("max_attempts must be an integer between 1 and 3.")
        result, inspection = self.application.recover_managed_service(
            self._identifier(payload), max_attempts=attempts,
        )
        return {"operation": self._plain(result), "service": self._plain(inspection)}

    def _operation_store(self) -> PostgresControlStore:
        if self.operation_store is None:
            raise RuntimeError("Durable operation storage is not configured.")
        return self.operation_store

    def _operations_list(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"state", "limit"})
        state = payload.get("state")
        limit = payload.get("limit", 100)
        if state is not None and (
            not isinstance(state, str)
            or state not in {"queued", "running", "succeeded", "failed", "cancelled"}
        ):
            raise ValueError("Invalid operation state filter.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000.")
        return {"operations": self._plain(
            self._operation_store().list_operations(state=state, limit=limit)
        )}

    def _operations_get(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"operation_id"})
        operation_id = payload.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id.strip() or operation_id != operation_id.strip():
            raise ValueError("A trimmed operation_id is required.")
        return {"operation": self._plain(self._operation_store().get_operation(operation_id))}

    def _operations_cancel(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"operation_id"})
        operation_id = payload.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id.strip() or operation_id != operation_id.strip():
            raise ValueError("A trimmed operation_id is required.")
        operation = self._operation_store().cancel_queued_operation(operation_id)
        return {"operation": self._plain(operation)}

    def _operations_reconcile(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"operation_id"})
        operation_id = payload.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id.strip() or operation_id != operation_id.strip():
            raise ValueError("A trimmed operation_id is required.")
        if self.operation_reconciler is None:
            raise RuntimeError("An authoritative operation reconciler is not configured.")
        operation = self.operation_reconciler.reconcile(operation_id)
        return {"operation": self._plain(operation)}

    def _operations_reconnect(self, payload: Mapping[str, Any]) -> dict:
        """Return a fresh operation snapshot plus events after the client's cursor."""
        self._only(payload, {"operation_id", "after_sequence", "limit"})
        operation_id = payload.get("operation_id")
        after_sequence = payload.get("after_sequence", 0)
        limit = payload.get("limit", 100)
        if not isinstance(operation_id, str) or not operation_id.strip() or operation_id != operation_id.strip():
            raise ValueError("A trimmed operation_id is required.")
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000.")
        store = self._operation_store()
        operation, events = store.reconnect_operation(
            operation_id, after_sequence=after_sequence, limit=limit,
        )
        has_more = len(events) > limit
        page = events[:limit]
        next_sequence = max(
            (event.sequence for event in page),
            default=after_sequence,
        )
        return {
            "operation": self._plain(operation),
            "events": self._plain(page),
            "next_sequence": next_sequence,
            "has_more": has_more,
        }

    def _operations_events(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"operation_id", "after_sequence", "limit"})
        operation_id = payload.get("operation_id")
        after_sequence = payload.get("after_sequence", 0)
        limit = payload.get("limit", 100)
        if not isinstance(operation_id, str) or not operation_id.strip() or operation_id != operation_id.strip():
            raise ValueError("A trimmed operation_id is required.")
        if isinstance(after_sequence, bool) or not isinstance(after_sequence, int) or after_sequence < 0:
            raise ValueError("after_sequence must be a non-negative integer.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("limit must be between 1 and 1000.")
        store = self._operation_store()
        # Validate existence before paging so an unknown operation is never
        # confused with a valid operation that simply has no events yet.
        store.get_operation(operation_id)
        events = store.list_events(
            operation_id, after_sequence=after_sequence, limit=limit,
        )
        return {"events": self._plain(events)}

    def _integrations_install(self, payload: Mapping[str, Any]) -> dict:
        self._only(payload, {"integrations", "offline", "wheelhouse"})
        offline = payload.get("offline", False)
        wheelhouse = payload.get("wheelhouse")
        if not isinstance(offline, bool):
            raise ValueError("offline must be a boolean.")
        if wheelhouse is not None and (
            not isinstance(wheelhouse, str) or not wheelhouse.strip()
        ):
            raise ValueError("wheelhouse must be a non-empty path string.")
        results = self.application.ensure_integrations(
            self._identifiers(payload),
            wheelhouse=wheelhouse,
            offline=offline,
        )
        return {"results": self._plain(results)}
