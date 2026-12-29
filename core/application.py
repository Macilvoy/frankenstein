from __future__ import annotations

import os
import json
import shutil
from dataclasses import dataclass, field, replace
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from time import perf_counter
from uuid import UUID

from core.context.contracts import ContextEngineProtocol
from core.context.engine import ContextEngine
from core.context.evaluation import ContextPreparationMetrics
from core.context.models import ContextRequest, ContextResult, ContextSecurity
from core.context.providers import KnowledgeProvider, MemoryProvider
from core.context.retrieval import RepositoryRetriever
from core.resources.task_store import TaskResourceStore
from core.context.hindsight import (
    HindsightMemoryConfig,
    HindsightMemoryProvider,
)
from core.context.openwiki import OpenWikiKnowledgeProvider
from core.context.llmlingua import LLMLinguaCompressor
from core.context.llmlingua_runtime import LLMLinguaRuntimeAdapter
from core.environment import EnvironmentManager
from core.environment.manager import EnvironmentDiagnosticSnapshot
from core.environment.services import ServiceInspection, ServiceOperationResult
from core.projects.location_registry import ProjectLocationRegistry
from core.projects.runtime import load_registered_project_runtime
from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.database import DatabaseSettings
from core.orchestrator.bootstrap import create_local_database_runtime
from core.orchestrator.postgres import PostgresCredentialConnectionFactory
from core.credentials.authorization import CredentialAuthorizationRequest
from core.credentials.leases import CredentialLease
from core.credentials.resolver import CredentialResolver
from core.credentials.providers import OSCredentialStoreProvider
from core.credentials.references import CredentialReference
from core.orchestrator.repositories import PostgresTaskRepository
from core.orchestrator.workers import WorkerCoordinator
from core.orchestrator.controls import TaskControlService
from core.orchestrator.models import TaskRecord
from core.orchestrator.service import OrchestrationService
from core.policies.authorization import AuthorizationPolicyEvaluator
from integrations.registry import (
    HarnessRegistry,
    build_default_harness_registry,
)
from integrations.execution import HarnessExecutionCoordinator
from integrations.worker import HarnessWorker
from integrations.worker_service import WorkerService
from integrations.task_request import TaskExecutionRequestFactory


@dataclass(frozen=True)
class ContextBuildOutcome:
    """Context result paired with its preparation-time evaluation metrics."""

    result: ContextResult
    metrics: ContextPreparationMetrics


def _context_security_for_project(
    memory_provider: Any,
    project_id: str | None,
) -> ContextSecurity:
    """Grant read-only memory scope only for the resolved project bank."""
    config = getattr(memory_provider, "config", None)
    scope = getattr(config, "authorization_scope", None)
    resolver = getattr(config, "bank_id_for_project", None)
    banks = getattr(config, "project_bank_ids", {})
    bank_id = None
    if callable(resolver):
        bank_id = resolver(project_id)
    elif isinstance(banks, Mapping) and project_id is not None:
        bank_id = banks.get(project_id)
    if (
        project_id is not None
        and isinstance(bank_id, str)
        and bank_id.strip()
        and isinstance(scope, str)
        and scope.strip()
    ):
        return ContextSecurity(authorization_scopes=(scope,))
    return ContextSecurity()


def _context_budget_for_attempt(attempt: Any | None) -> tuple[int, dict[str, object]]:
    """Derive a bounded context allowance from the persisted model assignment."""
    metadata = getattr(attempt, "metadata", {}) if attempt is not None else {}
    if not isinstance(metadata, dict):
        metadata = {}

    def positive_int(*names: str) -> int | None:
        for name in names:
            value = metadata.get(name)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        return None

    context_window = positive_int(
        "effective_context_window", "context_window",
        "context_window_tokens", "max_context_tokens", "max_context",
    )
    output_reserve = positive_int(
        "output_token_reserve", "max_output_tokens", "output_tokens",
    )
    harness_overhead = positive_int("harness_context_overhead_tokens")
    if context_window is not None:
        output_reserve = output_reserve or min(8192, max(2048, context_window // 8))
        harness_overhead = harness_overhead or min(4096, max(1024, context_window // 16))
        budget = context_window - output_reserve - harness_overhead
        if budget < 1024:
            raise ValueError(
                "Assigned model context window leaves less than 1,024 tokens "
                "for prepared context after output and harness reserves."
            )
    else:
        configured = os.environ.get("FRANKENSTEIN_CONTEXT_TOKEN_BUDGET", "16000")
        try:
            budget = int(configured)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                "FRANKENSTEIN_CONTEXT_TOKEN_BUDGET must be a positive integer."
            ) from exc
        if budget < 1024:
            raise ValueError(
                "FRANKENSTEIN_CONTEXT_TOKEN_BUDGET must be at least 1,024."
            )

    constraints: dict[str, object] = {
        "model_id": getattr(attempt, "model_id", None) if attempt is not None else None,
        "harness_id": getattr(attempt, "harness_id", None) if attempt is not None else None,
        "context_window": context_window,
        "output_token_reserve": output_reserve,
        "harness_overhead_tokens": harness_overhead,
        "budget_source": "model_assignment" if context_window is not None else "application_default",
    }
    return budget, constraints


@dataclass
class ApplicationRuntime:
    """Own the shared environment and context service lifecycle."""

    environment: EnvironmentManager
    context: ContextEngineProtocol
    diagnostics: list[str] = field(default_factory=list)
    location_registry: ProjectLocationRegistry | None = None
    builtin_resource_root: Path | None = None
    global_resource_root: Path | None = None
    _closed: bool = False
    _context_providers_started: bool = False
    database_runtime: DatabaseRuntime | None = None
    task_repository: PostgresTaskRepository | None = None
    task_resource_store: TaskResourceStore | None = None
    worker_coordinator: WorkerCoordinator | None = None
    task_control_service: TaskControlService | None = None
    orchestration: OrchestrationService | None = None
    harness_registry: HarnessRegistry | None = None
    harness_execution_coordinator: HarnessExecutionCoordinator | None = None
    authorization_evaluator: AuthorizationPolicyEvaluator | None = None
    policy_context_provider: Any = None
    project_authorization_resolver: Any = None

    def inspect_environment(self) -> EnvironmentDiagnosticSnapshot:
        """Return a read-only environment snapshot for headless interfaces."""
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        return self.environment.diagnose_environment()

    def diagnose_managed_services(self) -> tuple[ServiceInspection, ...]:
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        return self.environment.services.diagnose_services()

    def plan_environment_installation(self, identifiers=None) -> tuple[dict, ...]:
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        return self.environment.plan_installation(identifiers)

    def ensure_integrations(self, identifiers=None, *, wheelhouse=None, offline=False):
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        return self.environment.ensure_integrations(
            identifiers, wheelhouse=wheelhouse, offline=offline,
        )

    def list_managed_services(self):
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        return self.environment.services.list_services()

    def inspect_managed_service(self, identifier: str) -> ServiceInspection:
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        return self.environment.services.inspect(identifier)

    def start_managed_service(self, identifier: str) -> tuple[ServiceOperationResult, ServiceInspection]:
        """Start a service and return its separately observed health state."""
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        operation = self.environment.services.start(identifier)
        inspection = self.environment.services.health_check(identifier)
        if operation.success and (inspection.state != "ready" or inspection.healthy is not True):
            raise RuntimeError(
                f"Service {identifier!r} did not become healthy after startup: "
                f"{inspection.diagnostic or inspection.state}."
            )
        return operation, inspection

    def recover_managed_service(
        self, identifier: str, *, max_attempts: int = 2,
    ) -> tuple[ServiceOperationResult, ServiceInspection]:
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        operation = self.environment.services.recover(
            identifier, max_attempts=max_attempts,
        )
        inspection = self.environment.services.inspect(identifier)
        if operation.success and (inspection.state != "ready" or inspection.healthy is not True):
            raise RuntimeError(
                f"Service {identifier!r} recovery did not establish readiness: "
                f"{inspection.diagnostic or inspection.state}."
            )
        return operation, inspection

    def stop_managed_service(self, identifier: str) -> tuple[ServiceOperationResult, ServiceInspection]:
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        operation = self.environment.services.stop(identifier)
        inspection = self.environment.services.inspect(identifier)
        if operation.success and inspection.state not in {"stopped", "not_installed"}:
            raise RuntimeError(
                f"Service {identifier!r} did not reach a stopped state: "
                f"{inspection.diagnostic or inspection.state}."
            )
        return operation, inspection

    def _start_context_providers(self) -> None:
        """Start optional context providers once without blocking worker startup."""
        if self._context_providers_started:
            return
        # Mark the attempt before invoking provider code. A partially started
        # provider must not be started a second time if another provider or a
        # custom ContextEngine implementation fails during activation.
        self._context_providers_started = True
        start = getattr(self.context, "start", None)
        if not callable(start):
            return
        try:
            diagnostics = start()
            for diagnostic in diagnostics or ():
                if isinstance(diagnostic, str) and diagnostic.strip():
                    self.diagnostics.append(diagnostic)
        except Exception as exc:
            # Context providers are optional at application startup. Preserve
            # the failure as a type-only diagnostic; required-source requests
            # still fail closed later in ContextEngine retrieval.
            self.diagnostics.append(
                "Context Engine provider startup unavailable: "
                f"{type(exc).__name__}."
            )

    def start_required_services(
        self,
        required_service_ids: tuple[str, ...] | None = None,
    ) -> tuple:
        """Start and verify services required by the configured application.

        By default, PostgreSQL is required only when orchestration is
        configured. Callers may provide an explicit service list for other
        capability-specific startup paths. Existing healthy services are
        reused; installation and database migrations remain separate steps.
        """
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        if required_service_ids is None:
            required_service_ids = (
                ("postgresql",) if self.orchestration is not None else ()
            )

        if not isinstance(required_service_ids, tuple) or any(
            not isinstance(item, str) or not item.strip()
            for item in required_service_ids
        ):
            raise TypeError("required_service_ids must be a tuple of non-empty strings.")

        if len({item.casefold() for item in required_service_ids}) != len(
            required_service_ids
        ):
            raise ValueError("Required service identifiers must be unique.")

        if not required_service_ids:
            return ()

        service_manager = getattr(self.environment, "services", None)
        if service_manager is None:
            raise RuntimeError(
                "Required services cannot be started: Environment Manager "
                "does not expose a service manager."
            )

        results = []
        for identifier in required_service_ids:
            operation = service_manager.start(identifier)
            inspection = service_manager.health_check(identifier)
            if (
                not operation.success
                or inspection.state != "ready"
                or inspection.healthy is not True
            ):
                diagnostic = inspection.diagnostic or operation.diagnostic
                raise RuntimeError(
                    f"Required service {identifier!r} is not ready: "
                    f"{diagnostic or inspection.state}."
                )
            results.append(operation)
            self.diagnostics.append(
                f"Required service {identifier} is ready."
            )

        return tuple(results)

    def discover_capabilities(self):
        """Discover currently available harness/model targets on explicit request.

        Model discovery is intentionally lazy: application startup does not
        invoke external CLIs or refresh provider catalogs.
        """
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        if self.harness_registry is None:
            raise RuntimeError("Harness registry is not configured.")

        from core.orchestrator.capabilities import CapabilityCatalog
        from integrations.model_discovery import (
            CodexModelDiscoveryProvider,
            CompositeModelDiscoveryProvider,
            HermesModelDiscoveryProvider,
            OmpModelDiscoveryProvider,
        )

        provider = CompositeModelDiscoveryProvider((
            CodexModelDiscoveryProvider(),
            HermesModelDiscoveryProvider(),
            OmpModelDiscoveryProvider(),
        ))
        catalog = CapabilityCatalog(
            registry=self.harness_registry,
            model_provider=provider,
            compatibility_provider=provider,
        )
        return catalog.discover()

    def create_task_preparation_coordinator(
        self,
        *,
        analyzer,
        routing_profiles: Sequence,
        roles: Sequence,
        required_context_tokens: int = 0,
    ):
        """Compose durable task preparation with this runtime's verified discovery.

        The returned coordinator can analyze, obtain explicit approval and
        prepare a queued attempt. It does not start a worker or dispatch a harness.
        """
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        if self.orchestration is None:
            raise RuntimeError("PostgreSQL orchestration is not configured.")
        if self.harness_registry is None:
            raise RuntimeError("Harness registry is not configured.")

        from core.orchestrator.preparation import TaskPreparationCoordinator

        def _validate_project_context(task: TaskRecord) -> ContextResult:
            if task.request.project_id is not None:
                # Preparation can build project context before dispatch. Start
                # local providers here as well as in worker startup so Hindsight
                # is available to the preflight recall.
                self._start_context_providers()
            location_id = (
                UUID(task.request.checkout_id)
                if task.request.checkout_id is not None
                else None
            )
            token_budget, model_constraints = _context_budget_for_attempt(None)
            started = perf_counter()
            result = self._build_context_result(
                ContextRequest(
                    task_id=str(task.id),
                    task_description=task.request.request,
                    project_id=task.request.project_id,
                    checkout_location_id=task.request.checkout_id,
                    token_budget=token_budget,
                    model_constraints=model_constraints,
                    security_context=_context_security_for_project(
                        getattr(self.context, "memory_provider", None),
                        task.request.project_id,
                    ),
                    task_resources=task.request.task_resources,
                ),
                location_id=location_id,
            )
            return replace(
                result,
                preparation_ms=(perf_counter() - started) * 1000.0,
            )

        def _validate_project_resource_compatibility(
            task: TaskRecord, harness_id: str,
        ) -> None:
            if task.request.project_id is None:
                return
            if self.location_registry is None:
                raise RuntimeError("Project location registry is not configured.")
            if self.builtin_resource_root is None or self.global_resource_root is None:
                raise RuntimeError("Resource roots are not configured.")
            location_id = (
                UUID(task.request.checkout_id)
                if task.request.checkout_id is not None
                else None
            )
            runtime = load_registered_project_runtime(
                task.request.project_id,
                builtin_root=self.builtin_resource_root,
                global_root=self.global_resource_root,
                location_registry=self.location_registry,
                location_id=location_id,
            )
            for resource in runtime.resources.resources:
                compatibility = resource.manifest.get("compatibility", {})
                supported_harnesses = compatibility.get("harnesses", ())
                if supported_harnesses and harness_id.casefold() not in {
                    item.casefold() for item in supported_harnesses
                }:
                    raise RuntimeError(
                        f"Project resource '{resource.manifest['id']}@{resource.manifest['version']}' "
                        f"does not support selected harness '{harness_id}'."
                    )

        return TaskPreparationCoordinator(
            orchestration=self.orchestration,
            analyzer=analyzer,
            capability_catalog=self,
            routing_profiles=routing_profiles,
            roles=roles,
            required_context_tokens=required_context_tokens,
            project_context_builder=_validate_project_context,
            project_resource_compatibility_validator=(
                _validate_project_resource_compatibility
            ),
        )

    def create_harness_worker(
        self,
        *,
        request_factory=None,
        worker_id: str,
        lease_seconds: int = 60,
        authorization_evaluator: AuthorizationPolicyEvaluator | None = None,
        policy_context_provider: Any = None,
    ) -> HarnessWorker:
        """Create a supervised worker using this application's shared services.

        Worker execution remains explicitly caller-managed. This method
        does not start a background loop or claim a task.
        """
        if self._closed:
            raise RuntimeError("Application runtime is closed.")

        if request_factory is None:
            if self.location_registry is None:
                raise RuntimeError(
                    "Default harness request construction requires the trusted "
                    "project-location registry."
                )

            def _validate_dispatch_resource_compatibility(
                task: TaskRecord, harness_id: str,
            ) -> None:
                if task.request.project_id is None:
                    return
                if self.builtin_resource_root is None or self.global_resource_root is None:
                    raise RuntimeError("Resource roots are not configured.")
                location_id = (
                    UUID(task.request.checkout_id)
                    if task.request.checkout_id is not None
                    else None
                )
                runtime = load_registered_project_runtime(
                    task.request.project_id,
                    builtin_root=self.builtin_resource_root,
                    global_root=self.global_resource_root,
                    location_registry=self.location_registry,
                    location_id=location_id,
                )
                for resource in runtime.resources.resources:
                    compatibility = resource.manifest.get("compatibility", {})
                    supported_harnesses = compatibility.get("harnesses", ())
                    if supported_harnesses and harness_id.casefold() not in {
                        item.casefold() for item in supported_harnesses
                    }:
                        raise RuntimeError(
                            f"Project resource '{resource.manifest['id']}@{resource.manifest['version']}' "
                            f"does not support selected harness '{harness_id}'."
                        )

            request_factory = TaskExecutionRequestFactory(
                location_registry=self.location_registry,
                project_resource_compatibility_validator=(
                    _validate_dispatch_resource_compatibility
                ),
            )

        evaluator = (
            authorization_evaluator
            if authorization_evaluator is not None
            else self.authorization_evaluator
        )
        if evaluator is None:
            raise RuntimeError(
                "Harness worker unavailable: an authorization policy evaluator "
                "is required for standard execution."
            )

        required = (
            self.orchestration,
            self.task_repository,
            self.worker_coordinator,
            self.harness_execution_coordinator,
        )
        if any(item is None for item in required):
            raise RuntimeError(
                "Harness worker unavailable: PostgreSQL orchestration "
                "and execution services are not configured."
            )

        resolved_provider = (
            policy_context_provider
            if policy_context_provider is not None
            else self.policy_context_provider
        )

        def _prepare_context(
            task: TaskRecord,
            *,
            events=(),
            attempt=None,
        ) -> ContextResult:
            approved_capabilities = ()
            approved_criteria = ()
            if any(
                getattr(event, "event_type", None) == "task_analysis.approved"
                for event in events
            ):
                _, approved_capabilities, approved_criteria = (
                    TaskExecutionRequestFactory.approved_inputs(task, events)
                )
            location_id = (
                UUID(task.request.checkout_id)
                if task.request.checkout_id is not None
                else None
            )
            token_budget, model_constraints = _context_budget_for_attempt(attempt)
            memory_security = _context_security_for_project(
                getattr(self.context, "memory_provider", None),
                task.request.project_id,
            )
            context_request = ContextRequest(
                task_id=str(task.id),
                task_description=task.request.request,
                project_id=task.request.project_id,
                checkout_location_id=task.request.checkout_id,
                acceptance_criteria=tuple(dict.fromkeys(
                    (*task.request.acceptance_criteria, *approved_criteria)
                )),
                execution_role=getattr(attempt, "role_id", None),
                context_requirements=tuple(dict.fromkeys(
                    (*task.request.explicit_requirements, *approved_capabilities)
                )),
                token_budget=token_budget,
                model_constraints=model_constraints,
                security_context=memory_security,
                task_resources=task.request.task_resources,
            )
            started = perf_counter()
            result = self._build_context_result(
                context_request,
                location_id=location_id,
            )
            return replace(
                result,
                preparation_ms=(perf_counter() - started) * 1000.0,
            )

        return HarnessWorker(
            orchestration=self.orchestration,
            repository=self.task_repository,
            worker_coordinator=self.worker_coordinator,
            execution_coordinator=self.harness_execution_coordinator,
            request_factory=request_factory,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            authorization_evaluator=evaluator,
            context_builder=_prepare_context,
            policy_context_provider=resolved_provider,
            enforce_trusted_dispatch=True,
        )

    def create_worker_service(
        self,
        *,
        request_factory=None,
        worker_id: str,
        lease_seconds: int = 60,
        poll_interval_seconds: float = 1.0,
        max_active_executions: int = 1,
        max_recoveries_per_cycle: int = 2,
        max_consecutive_failures: int = 5,
        maximum_backoff_seconds: float = 30.0,
        idle_timeout_seconds: float | None = None,
        authorization_evaluator: AuthorizationPolicyEvaluator | None = None,
        policy_context_provider: Any = None,
        startup_recovery=None,
        recover_before_ready: bool = False,
    ) -> WorkerService:
        """Create an independently hosted worker process service.

        The returned service owns the supervision loop, not ApplicationRuntime.
        Its host must request shutdown and allow active native executions to
        drain before closing this application runtime.
        """
        # Validate the trusted authorization and execution composition before
        # starting external services or opening their process lifecycles.
        worker = self.create_harness_worker(
            request_factory=request_factory,
            worker_id=worker_id,
            lease_seconds=lease_seconds,
            authorization_evaluator=authorization_evaluator,
            policy_context_provider=policy_context_provider,
        )
        self.start_required_services()
        self._start_context_providers()
        return WorkerService(
            worker,
            poll_interval_seconds=poll_interval_seconds,
            max_active_executions=max_active_executions,
            max_recoveries_per_cycle=max_recoveries_per_cycle,
            max_consecutive_failures=max_consecutive_failures,
            maximum_backoff_seconds=maximum_backoff_seconds,
            idle_timeout_seconds=idle_timeout_seconds,
            startup_recovery=startup_recovery,
            recover_before_ready=recover_before_ready,
        )

    def close(self) -> None:
        """Close context resources before shutting down managed integrations."""
        if self._closed:
            return
        self._closed = True

        failures = []
        try:
            self.context.close()
        except Exception as exc:
            failures.append(
                f"Context Engine: {type(exc).__name__}"
            )

        try:
            self.environment.close()
        except Exception as exc:
            failures.append(
                f"Environment Manager: {type(exc).__name__}"
            )

        if failures:
            raise RuntimeError(
                "Application shutdown encountered errors: "
                + "; ".join(failures)
            )

    def build_context(
        self,
        request: ContextRequest,
        *,
        location_id: UUID | None = None,
    ) -> ContextResult:
        """Build context, preserving the original result-only API."""
        return self.build_context_with_metrics(
            request,
            location_id=location_id,
        ).result

    def build_context_with_metrics(
        self,
        request: ContextRequest,
        *,
        location_id: UUID | None = None,
    ) -> "ContextBuildOutcome":
        """Build context and return measured preparation metrics."""
        started = perf_counter()
        result = self._build_context_result(
            request,
            location_id=location_id,
        )
        elapsed_ms = (perf_counter() - started) * 1000.0
        result = replace(result, preparation_ms=elapsed_ms)
        metrics = ContextPreparationMetrics.from_result(
            result,
            preparation_ms=elapsed_ms,
        )
        return ContextBuildOutcome(result=result, metrics=metrics)

    def resource_service(self, project_id: str, *, location_id: UUID | None = None):
        """Return resource lifecycle operations bound to a verified checkout."""
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        if self.location_registry is None:
            raise RuntimeError("Project location registry is not configured.")
        if self.builtin_resource_root is None or self.global_resource_root is None:
            raise RuntimeError("Built-in and global resource roots are required.")
        from core.resources.service import ProjectResourceService

        return ProjectResourceService.for_registered_project(
            project_id,
            builtin_root=self.builtin_resource_root,
            global_root=self.global_resource_root,
            registry=self.location_registry,
            location_id=location_id,
        )

    def resource_retention_inventory(self):
        """Return a read-only inventory using all configured reference sources.

        The task repository and task resource store are always forwarded
        together when configured. Supplying only one deliberately produces
        an incomplete inventory in ProjectResourceService; the application
        never silently omits task references from a configured subsystem.
        """
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        if self.location_registry is None:
            raise RuntimeError("Project location registry is not configured.")
        from core.resources.service import ProjectResourceService

        return ProjectResourceService.retention_inventory(
            registry=self.location_registry,
            task_repository=self.task_repository,
            task_resource_store=self.task_resource_store,
        )

    def _build_context_result(
        self,
        request: ContextRequest,
        *,
        location_id: UUID | None = None,
    ) -> ContextResult:
        """Build context using a verified, registered project checkout."""
        if self._closed:
            raise RuntimeError("Application runtime is closed.")

        if request.project_id is None:
            if location_id is not None:
                raise ValueError(
                    "A checkout location cannot be selected without a project."
                )
            return self.context.build(request)

        if self.location_registry is None:
            raise RuntimeError("Project location registry is not configured.")
        if self.builtin_resource_root is None:
            raise RuntimeError("Built-in resource root is not configured.")
        if self.global_resource_root is None:
            raise RuntimeError(
                "Global resource root is not configured. Set "
                "global_resource_root when creating the application."
            )

        requested_location = location_id
        if request.checkout_location_id is not None:
            try:
                request_location = UUID(request.checkout_location_id)
            except (ValueError, TypeError, AttributeError) as exc:
                raise ValueError(
                    "checkout_location_id must be a valid UUID."
                ) from exc

            if requested_location is not None and requested_location != request_location:
                raise ValueError(
                    "location_id conflicts with request.checkout_location_id."
                )
            requested_location = request_location

        runtime = load_registered_project_runtime(
            request.project_id,
            builtin_root=self.builtin_resource_root,
            global_root=self.global_resource_root,
            location_registry=self.location_registry,
            location_id=requested_location,
        )

        snapshot = runtime.location_snapshot
        if snapshot is None:
            raise RuntimeError(
                "Verified project runtime did not retain its location snapshot."
            )

        normalized_request = replace(
            request,
            checkout_location_id=str(snapshot.location_id),
        )
        return self.context.build(
            normalized_request,
            project_runtime=runtime,
        )

    def __enter__(self) -> "ApplicationRuntime":
        if self._closed:
            raise RuntimeError("Application runtime is closed.")
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.close()
        return False


def create_application(
    *,
    runtime_root: str | Path | None = None,
    python_executable: str | None = None,
    llmlingua_python_executable: str | None = None,
    retriever: RepositoryRetriever | None = None,
    task_resource_store: TaskResourceStore | None = None,
    memory_provider: MemoryProvider | None = None,
    knowledge_provider: KnowledgeProvider | None = None,
    location_registry: ProjectLocationRegistry | None = None,
    builtin_resource_root: str | Path | None = None,
    global_resource_root: str | Path | None = None,
    auto_activate_integrations: bool = True,
    database_runtime: DatabaseRuntime | None = None,
    database_settings: DatabaseSettings | None = None,
    database_credential_resolver: CredentialResolver | None = None,
    database_authorization_request_factory=None,
    database_allowed_scopes: tuple[str, ...] | None = None,
    database_lease_factory=None,
    database_connect_function=None,
    database_bootstrap_config_root: str | Path | None = None,
    authorization_evaluator: AuthorizationPolicyEvaluator | None = None,
    policy_context_provider: Any = None,
    project_authorization_resolver: Any = None,
    artifact_redactor: Any = None,
    harness_registry: HarnessRegistry | None = None,
    harness_registry_factory: Callable[[DatabaseRuntime | None], HarnessRegistry] | None = None,
) -> ApplicationRuntime:
    """Compose shared application services without loading models at startup.

    Optional integration failures are recorded as diagnostics and do not
    prevent the core application from starting.
    """
    resolved_runtime_root = (
        Path(runtime_root).expanduser().resolve()
        if runtime_root is not None
        else None
    )

    compressor_python = llmlingua_python_executable
    if compressor_python is None and resolved_runtime_root is not None:
        environment_dir = resolved_runtime_root / "python" / "llmlingua"
        interpreter = (
            environment_dir / "Scripts" / "python.exe"
            if os.name == "nt"
            else environment_dir / "bin" / "python"
        )
        compressor_python = str(interpreter)

    compressor = LLMLinguaCompressor(
        python_executable=compressor_python
    )
    adapter = LLMLinguaRuntimeAdapter(compressor=compressor)

    environment = EnvironmentManager(
        runtime_root=resolved_runtime_root,
        python_executable=python_executable,
        runtime_adapters={"llmlingua": adapter},
    )

    diagnostics: list[str] = []
    resolved_location_registry = location_registry or ProjectLocationRegistry()
    resolved_builtin_root = (
        Path(builtin_resource_root).expanduser().resolve()
        if builtin_resource_root is not None
        else Path(__file__).resolve().parent.parent / "resources"
    )
    resolved_global_root = (
        Path(global_resource_root).expanduser().resolve()
        if global_resource_root is not None
        else None
    )

    try:
        if auto_activate_integrations:
            try:
                if not environment.integration_activation_allowed("llmlingua"):
                    diagnostics.append(
                        "LLMLingua was not activated: integration policy "
                        "disables activation or could not be loaded."
                    )
                else:
                    status = environment.inspect_integration("llmlingua")
                    if status.installed is True:
                        environment.activate_integration("llmlingua")
                        diagnostics.append(
                            "LLMLingua adapter activated; model loading remains lazy."
                        )
                    else:
                        diagnostics.append(
                            "LLMLingua was not activated: managed installation "
                            "is not confirmed. Run ensure_integration('llmlingua')."
                        )
            except Exception as exc:
                diagnostics.append(
                    f"LLMLingua activation skipped: "
                    f"{type(exc).__name__}"
                )

        # Hindsight and OpenWiki are local context providers, not remote
        # startup dependencies. Configure Hindsight automatically with its
        # deterministic project-bank convention; explicit mappings only
        # override that convention. Discover OpenWiki when locally installed.
        if auto_activate_integrations:
            if memory_provider is not None:
                diagnostics.append(
                    "Local Hindsight discovery skipped: an explicit memory "
                    "provider was injected."
                )
            else:
                bank_mapping = {}
                mapping_text = os.environ.get(
                    "FRANKENSTEIN_HINDSIGHT_PROJECT_BANKS", ""
                ).strip()
                if mapping_text and mapping_text != "{}":
                    try:
                        parsed_mapping = json.loads(mapping_text)
                        if (
                            not isinstance(parsed_mapping, dict)
                            or any(
                                not isinstance(project, str) or not project.strip()
                                or not isinstance(bank, str) or not bank.strip()
                                for project, bank in parsed_mapping.items()
                            )
                        ):
                            raise ValueError("Invalid project bank mapping.")
                        bank_mapping = parsed_mapping
                    except (TypeError, ValueError, json.JSONDecodeError):
                        diagnostics.append(
                            "Local Hindsight project-bank overrides are invalid; "
                            "using the deterministic project-<stable-project-id> convention."
                        )
                try:
                    hindsight_scripts = (
                        "Scripts" if os.name == "nt" else "bin"
                    )
                    runtime_root = getattr(environment, "runtime_root", None)
                    hindsight_executable = (
                        Path(runtime_root)
                        / "python"
                        / "hindsight-api"
                        / hindsight_scripts
                        / ("hindsight-api.exe" if os.name == "nt" else "hindsight-api")
                        if runtime_root is not None
                        else None
                    )
                    memory_provider = HindsightMemoryProvider(
                        HindsightMemoryConfig(
                            base_url=os.environ.get(
                                "FRANKENSTEIN_HINDSIGHT_URL",
                                "http://127.0.0.1:8890",
                            ),
                            project_bank_ids=bank_mapping,
                        ),
                        executable=(
                            str(hindsight_executable)
                            if hindsight_executable is not None and hindsight_executable.is_file()
                            else None
                        ),
                        discover_executable_from_path=False,
                        credential_provider=OSCredentialStoreProvider(),
                        credential_reference=CredentialReference(
                            id="local-model-api-key", scope="user-global",
                            provider="os_credential_store", key="local-model-api-key",
                            type="api_key",
                            metadata={"description": "Shared local model endpoint API key"},
                        ),
                        reuse_existing_endpoint=bool(
                            os.environ.get("FRANKENSTEIN_HINDSIGHT_URL", "").strip()
                        ),
                    )
                    diagnostics.append(
                        "Local Hindsight read-only memory provider configured "
                        "with deterministic project-bank resolution."
                    )
                except Exception as exc:
                    diagnostics.append(
                        "Local Hindsight configuration unavailable: "
                        f"{type(exc).__name__}"
                    )

        openwiki_package_root = os.environ.get(
            "FRANKENSTEIN_OPENWIKI_PACKAGE_ROOT"
        )
        openwiki_requested = (
            bool(openwiki_package_root)
            or os.environ.get("FRANKENSTEIN_OPENWIKI_ENABLED", "")
            .strip().lower() in {"1", "true", "yes", "on"}
            or (
                bool(os.environ.get("FRANKENSTEIN_OPENWIKI_NODE") or shutil.which("node"))
                and bool(shutil.which("npm"))
            )
        )
        if auto_activate_integrations and openwiki_requested:
            if knowledge_provider is not None:
                diagnostics.append(
                    "OpenWiki environment configuration skipped: "
                    "an explicit knowledge provider was injected."
                )
            else:
                try:
                    knowledge_provider = OpenWikiKnowledgeProvider(
                        package_root=openwiki_package_root,
                        node_executable=(
                            os.environ.get("FRANKENSTEIN_OPENWIKI_NODE")
                            or shutil.which("node")
                        ),
                    )
                    diagnostics.append(
                        "Local OpenWiki read-only project knowledge provider configured."
                    )
                except Exception as exc:
                    diagnostics.append(
                        f"Local OpenWiki configuration unavailable: {type(exc).__name__}"
                    )
        elif auto_activate_integrations and knowledge_provider is None:
            diagnostics.append(
                "Local OpenWiki is not configured: Node.js, npm, or the OpenWiki "
                "retrieval package was not discovered. Install/configure it to "
                "enable project knowledge retrieval."
            )

        context = ContextEngine(
            retriever=retriever,
            memory_provider=memory_provider,
            knowledge_provider=knowledge_provider,
            environment_manager=environment,
            task_resource_store=task_resource_store,
        )

        task_repository = None
        worker_coordinator = None
        task_control_service = None
        orchestration = None
        if harness_registry is not None and harness_registry_factory is not None:
            raise ValueError("Supply either harness_registry or harness_registry_factory, not both.")
        if harness_registry_factory is not None and not callable(harness_registry_factory):
            raise TypeError("harness_registry_factory must be callable")
        harness_execution_coordinator = None

        credential_configuration = (
            database_settings is not None
            or database_credential_resolver is not None
            or database_authorization_request_factory is not None
            or database_allowed_scopes is not None
            or database_lease_factory is not None
            or (
                database_connect_function is not None
                and database_bootstrap_config_root is None
            )
        )

        if database_runtime is not None and credential_configuration:
            raise ValueError(
                "Supply either database_runtime or credential-based "
                "database configuration, not both."
            )

        resolved_database_runtime = database_runtime

        if database_bootstrap_config_root is not None:
            if (
                database_runtime is not None
                or database_settings is not None
                or database_credential_resolver is not None
                or database_authorization_request_factory is not None
                or database_allowed_scopes is not None
                or database_lease_factory is not None
            ):
                raise ValueError(
                    "Database bootstrap cannot be combined with "
                    "another database configuration mode."
                )

            resolved_database_runtime = create_local_database_runtime(
                config_root=database_bootstrap_config_root,
                connect_function=database_connect_function,
            )
            diagnostics.append(
                "Local PostgreSQL bootstrap configuration loaded. "
                "Database connections and migrations remain caller-managed."
            )

        if credential_configuration:
            if (
                database_settings is None
                or database_credential_resolver is None
                or database_authorization_request_factory is None
                or database_allowed_scopes is None
            ):
                raise ValueError(
                    "Credential-based database configuration requires "
                    "settings, a credential resolver, a trusted authorization "
                    "request factory and explicit allowed scopes."
                )

            connection_factory = PostgresCredentialConnectionFactory(
                credential_resolver=database_credential_resolver,
                request_factory=database_authorization_request_factory,
                allowed_scopes=database_allowed_scopes,
                lease_factory=database_lease_factory,
                connect_function=database_connect_function,
            )

            resolved_database_runtime = DatabaseRuntime(
                settings=database_settings,
                connection_factory=connection_factory,
            )

            diagnostics.append(
                "PostgreSQL credential connection factory configured. "
                "Connection establishment and migrations remain caller-managed."
            )

        if harness_registry_factory is not None:
            resolved_harness_registry = harness_registry_factory(resolved_database_runtime)
        else:
            resolved_harness_registry = (
                harness_registry if harness_registry is not None
                else build_default_harness_registry()
            )
        if not isinstance(resolved_harness_registry, HarnessRegistry):
            raise TypeError("harness registry composition must return a HarnessRegistry")

        if resolved_database_runtime is not None:
            # Construction is lazy: no database connection or migration
            # is performed by create_application().
            task_repository = PostgresTaskRepository(
                resolved_database_runtime,
                project_authorization_resolver=project_authorization_resolver,
            )
            worker_coordinator = WorkerCoordinator(resolved_database_runtime)
            task_control_service = TaskControlService(resolved_database_runtime)

            orchestration = OrchestrationService(
                task_repository=task_repository,
                worker_coordinator=worker_coordinator,
                control_service=task_control_service,
                project_authorization_resolver=project_authorization_resolver,
                task_resource_store=task_resource_store,
            )

            harness_execution_coordinator = HarnessExecutionCoordinator(
                repository=task_repository,
                registry=resolved_harness_registry,
                artifact_redactor=artifact_redactor,
            )

            diagnostics.append(
                "Orchestration services configured. Database connectivity "
                "and schema migrations remain explicitly caller-managed."
            )


        return ApplicationRuntime(
            environment=environment,
            context=context,
            diagnostics=diagnostics,
            location_registry=resolved_location_registry,
            builtin_resource_root=resolved_builtin_root,
            global_resource_root=resolved_global_root,
            database_runtime=resolved_database_runtime,
            task_repository=task_repository,
            task_resource_store=task_resource_store,
            worker_coordinator=worker_coordinator,
            task_control_service=task_control_service,
            orchestration=orchestration,
            harness_registry=resolved_harness_registry,
            harness_execution_coordinator=harness_execution_coordinator,
            authorization_evaluator=authorization_evaluator,
            policy_context_provider=policy_context_provider,
            project_authorization_resolver=project_authorization_resolver,
        )

    except Exception:
        try:
            environment.close()
        except Exception:
            pass
        raise
