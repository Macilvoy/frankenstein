from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
import re
import unicodedata
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Callable, Mapping
from uuid import uuid4

from core.control.contracts import ControlError, ControlOperation
from core.control.store import (
    ControlOperationConflict,
    ControlOperationNotFound,
    PostgresControlStore,
)


def _validate_string_result_keys(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, child in value.items():
            if not isinstance(key, str):
                raise TypeError("Reconciliation result keys must be strings.")
            _validate_string_result_keys(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _validate_string_result_keys(child)


@dataclass(frozen=True)
class ControlOperationResolution:
    """Authoritative observation of an interrupted operation's external outcome."""

    state: str
    evidence_reference: str
    result: Mapping[str, Any] = field(default_factory=dict)
    error: ControlError | None = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self) -> None:
        if self.state not in {"succeeded", "failed"}:
            raise ValueError("Reconciliation must resolve to succeeded or failed.")
        if (
            not isinstance(self.evidence_reference, str)
            or not self.evidence_reference.strip()
            or self.evidence_reference != self.evidence_reference.strip()
            or len(self.evidence_reference) > 512
            or any(unicodedata.category(character) in {"Cc", "Cf"} for character in self.evidence_reference)
        ):
            raise ValueError("A valid evidence reference of at most 512 characters is required.")
        if not isinstance(self.result, Mapping):
            raise TypeError("Reconciliation result must be a mapping.")
        # Reject non-string keys distinctly before using the public operation
        # contract's recursive JSON validation and immutable snapshot semantics.
        _validate_string_result_keys(self.result)
        try:
            snapshot = ControlOperation(
                operation_id="resolution-validation",
                operation_type="control.reconcile",
                state="succeeded",
                submitted_at=datetime.now(timezone.utc),
                progress_percent=100,
                result=self.result,
            )
        except TypeError:
            raise ValueError("Reconciliation result must contain JSON-safe values.") from None
        object.__setattr__(self, "result", snapshot.result)
        if self.state == "failed" and not isinstance(self.error, ControlError):
            raise ValueError("A failed reconciliation requires a structured error.")
        if self.state == "succeeded" and self.error is not None:
            raise ValueError("A successful reconciliation cannot contain an error.")
        if self.state == "failed" and self.result:
            raise ValueError("A failed reconciliation cannot contain success result data.")
        if not isinstance(self.observed_at, datetime) or self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("Reconciliation observation time must be timezone-aware.")
        object.__setattr__(self, "observed_at", self.observed_at.astimezone(timezone.utc))


OutcomeResolver = Callable[[ControlOperation], ControlOperationResolution]


class ControlOperationResolverRegistry:
    """Dispatch reconciliation to one resolver registered for an exact operation type.

    Registration is explicit and additive. Missing operation types remain
    unresolved; there is deliberately no generic success heuristic.
    """

    __slots__ = ("_resolvers", "_frozen")

    def __setattr__(self, name: str, value: Any) -> None:
        if getattr(self, "_frozen", False):
            raise AttributeError("The operation resolver registry is frozen.")
        object.__setattr__(self, name, value)

    def __init__(self, resolvers: Mapping[str, OutcomeResolver] | None = None) -> None:
        self._resolvers: Mapping[str, OutcomeResolver] = {}
        self._frozen = False
        for operation_type, resolver in (resolvers or {}).items():
            self.register(operation_type, resolver)

    def freeze(self) -> ControlOperationResolverRegistry:
        """Freeze resolver routing when the registry becomes a recovery authority."""
        # Always seal the mapping, even if a caller toggled the private
        # composition flag before freeze. The flag alone is never the seal.
        object.__setattr__(self, "_resolvers", MappingProxyType(dict(self._resolvers)))
        object.__setattr__(self, "_frozen", True)
        return self

    def register(self, operation_type: str, resolver: OutcomeResolver) -> None:
        if self._frozen:
            raise RuntimeError("The operation resolver registry is frozen.")
        if (
            not isinstance(operation_type, str)
            or not re.fullmatch(r"[a-z][a-z0-9_.]{0,127}", operation_type)
        ):
            raise ValueError("A valid exact operation type is required.")
        if not callable(resolver):
            raise TypeError("An operation outcome resolver must be callable.")
        if operation_type in self._resolvers:
            raise ValueError(f"An outcome resolver is already registered for {operation_type}.")
        updated = dict(self._resolvers)
        updated[operation_type] = resolver
        self._resolvers = updated

    def __call__(self, operation: ControlOperation) -> ControlOperationResolution:
        if not isinstance(operation, ControlOperation):
            raise TypeError("Resolver registry requires a ControlOperation.")
        resolver = self._resolvers.get(operation.operation_type)
        if resolver is None:
            raise RuntimeError(
                f"No authoritative outcome resolver is registered for {operation.operation_type}."
            )
        resolution = resolver(operation)
        if not isinstance(resolution, ControlOperationResolution):
            raise TypeError("The operation-specific resolver returned an invalid resolution.")
        return resolution

    @property
    def operation_types(self) -> tuple[str, ...]:
        return tuple(sorted(self._resolvers))


@dataclass(frozen=True, slots=True, init=False)
class ManagedServiceOutcomeResolver:
    """Resolve managed-service lifecycle operations from a fresh service observation.

    The durable request context supplies only the registered service identifier.
    The ServiceManager remains the authority for adapter selection and observed
    service state; no process command or lifecycle mutation is invoked here.
    """

    _SERVICE_OPERATIONS = frozenset({
        "services.start", "services.stop", "services.recover",
    })

    service_manager: Any

    def __init__(self, service_manager) -> None:
        if service_manager is None or not callable(getattr(service_manager, "inspect", None)):
            raise TypeError("A managed ServiceManager is required.")
        if not callable(getattr(service_manager, "health_check", None)):
            raise TypeError("The managed ServiceManager must expose health_check().")
        object.__setattr__(self, "service_manager", service_manager)

    def __call__(self, operation: ControlOperation) -> ControlOperationResolution:
        if not isinstance(operation, ControlOperation):
            raise TypeError("A ControlOperation is required.")
        if operation.operation_type not in self._SERVICE_OPERATIONS:
            raise ValueError("Managed service resolver received an unsupported operation type.")
        identifier = operation.request_context.get("identifier")
        if (
            not isinstance(identifier, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", identifier)
        ):
            raise RuntimeError("The durable operation has no valid managed-service selector.")

        inspection = (
            self.service_manager.inspect(identifier)
            if operation.operation_type == "services.stop"
            else self.service_manager.health_check(identifier)
        )
        from core.environment.services import ServiceInspection
        if not isinstance(inspection, ServiceInspection):
            raise TypeError("Managed service inspection returned an invalid observation.")
        if inspection.identifier.casefold() != identifier.casefold():
            raise RuntimeError("Managed service inspection returned a mismatched identifier.")

        if operation.operation_type == "services.stop":
            if inspection.state in {"stopped", "not_installed"}:
                return ControlOperationResolution(
                    state="succeeded",
                    evidence_reference=f"managed-service:{identifier}:state:{inspection.state}",
                    result={"identifier": identifier, "observed_state": inspection.state},
                )
            if inspection.state in {"installed", "ready", "degraded", "unhealthy", "failed"}:
                return ControlOperationResolution(
                    state="failed",
                    evidence_reference=f"managed-service:{identifier}:state:{inspection.state}",
                    error=ControlError("service_not_stopped", "The managed service is not in a stopped state."),
                )
        else:
            if inspection.state == "ready" and inspection.healthy is True:
                return ControlOperationResolution(
                    state="succeeded",
                    evidence_reference=f"managed-service:{identifier}:healthy",
                    result={
                        "identifier": identifier, "observed_state": inspection.state,
                        "healthy": True,
                    },
                )
            if (
                inspection.state in {"not_installed", "installed", "stopped", "degraded", "unhealthy", "failed"}
                or (inspection.state == "ready" and inspection.healthy is False)
            ):
                return ControlOperationResolution(
                    state="failed",
                    evidence_reference=f"managed-service:{identifier}:state:{inspection.state}",
                    error=ControlError("service_not_ready", "The managed service is not confirmed healthy."),
                )
        raise RuntimeError("Managed service outcome is ambiguous; the operation remains unresolved.")


@dataclass(frozen=True, slots=True, init=False)
class ManagedIntegrationInstallOutcomeResolver:
    """Resolve integration installation from fresh per-integration status checks.

    Integrations whose installer cannot expose a definitive installed boolean
    deliberately remain unresolved instead of being treated as successful.
    """

    environment_manager: Any

    def __init__(self, environment_manager) -> None:
        if environment_manager is None:
            raise TypeError("An EnvironmentManager is required.")
        if not callable(getattr(environment_manager, "inspect_integration", None)):
            raise TypeError("EnvironmentManager must expose inspect_integration().")
        object.__setattr__(self, "environment_manager", environment_manager)

    def __call__(self, operation: ControlOperation) -> ControlOperationResolution:
        if not isinstance(operation, ControlOperation):
            raise TypeError("A ControlOperation is required.")
        if operation.operation_type != "integrations.install":
            raise ValueError("Integration resolver received an unsupported operation type.")
        selected = operation.request_context.get("integrations")
        if isinstance(selected, (tuple, list)) and selected and all(
            isinstance(item, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", item)
            for item in selected
        ):
            identifiers = tuple(selected)
        else:
            # Never infer recovery targets from today's defaults. The exact set
            # must have been captured when the original side effect was submitted.
            raise RuntimeError("The durable operation has no persisted integration selectors.")
        if len({item.casefold() for item in identifiers}) != len(identifiers):
            raise RuntimeError("The durable operation contains duplicate integration selectors.")
        if not identifiers:
            raise RuntimeError("The integration installation target set is empty or unavailable.")

        observations = []
        for identifier in identifiers:
            status = self.environment_manager.inspect_integration(identifier)
            from core.environment.integrations import IntegrationStatus
            if not isinstance(status, IntegrationStatus):
                raise TypeError("Integration inspection returned an invalid observation.")
            if status.identifier.casefold() != identifier.casefold():
                raise RuntimeError("Integration inspection returned a mismatched identifier.")
            observations.append((identifier, status.installed))

        if any(not isinstance(installed, bool) and installed is not None for _, installed in observations):
            raise RuntimeError("An integration has no authoritative installed-state observation (invalid type).")
        digest_input = json.dumps(observations, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
        evidence = f"integration-inspection:sha256:{digest}"
        failed = [identifier for identifier, installed in observations if installed is False]
        if failed:
            return ControlOperationResolution(
                state="failed", evidence_reference=evidence,
                error=ControlError(
                    "integration_install_incomplete",
                    "One or more integrations are not confirmed installed.",
                ),
            )
        if any(installed is None for _, installed in observations):
            raise RuntimeError("At least one integration has no authoritative installed-state observation.")
        return ControlOperationResolution(
            state="succeeded", evidence_reference=evidence,
            result={
                "integrations": [
                    {"identifier": identifier, "installed": True}
                    for identifier, _ in observations
                ],
            },
        )


def create_environment_operation_resolver_registry(environment_manager) -> ControlOperationResolverRegistry:
    """Compose the authoritative service and integration resolvers for one EnvironmentManager."""
    if environment_manager is None:
        raise TypeError("An EnvironmentManager is required.")
    service_manager = getattr(environment_manager, "services", None)
    service_resolver = ManagedServiceOutcomeResolver(service_manager)
    integration_resolver = ManagedIntegrationInstallOutcomeResolver(environment_manager)
    return ControlOperationResolverRegistry({
        "services.start": service_resolver,
        "services.stop": service_resolver,
        "services.recover": service_resolver,
        "integrations.install": integration_resolver,
    })


@dataclass(frozen=True, slots=True, init=False)
class ControlOperationReconciler:
    """Resolve interrupted running operations from domain-authoritative evidence.

    This component never invokes the original command or retries a side effect.
    The injected resolver must inspect the owning subsystem and return a
    conclusive succeeded/failed observation, or raise if the outcome is unknown.
    """

    store: PostgresControlStore
    outcome_resolver: OutcomeResolver

    def __init__(
        self, store: PostgresControlStore, *, outcome_resolver: OutcomeResolver,
    ) -> None:
        if not isinstance(store, PostgresControlStore):
            raise TypeError("A PostgresControlStore is required.")
        if not callable(outcome_resolver):
            raise TypeError("An authoritative outcome resolver is required.")
        if isinstance(outcome_resolver, ControlOperationResolverRegistry):
            outcome_resolver.freeze()
        object.__setattr__(self, "store", store)
        object.__setattr__(self, "outcome_resolver", outcome_resolver)

    def reconcile(self, operation_id: str) -> ControlOperation:
        lock = getattr(self.store, "operation_exclusive_lock", None)
        if not callable(lock):
            raise TypeError("The operation store must provide an exclusive operation lock.")
        # The lock serializes active execution and the full observe-and-commit
        # sequence across worker processes. Version checks remain the final write guard.
        with lock(operation_id):
            operation = self.store.get_operation(operation_id)
            if operation.state != "running":
                raise ControlOperationConflict(
                    "Only running operations with an uncertain outcome can be reconciled."
                )
            resolution = self.outcome_resolver(operation)
            if not isinstance(resolution, ControlOperationResolution):
                raise TypeError("The outcome resolver returned an invalid resolution.")
            event_id = f"evt-{uuid4().hex}"
            return self.store.transition_operation(
                operation_id,
                target_state=resolution.state,
                event_id=event_id,
                result=resolution.result if resolution.state == "succeeded" else None,
                error=resolution.error,
                expected_version=operation.version,
                event_payload={
                    "reconciled": True,
                    "evidence_reference": resolution.evidence_reference,
                    "observed_at": resolution.observed_at.isoformat(),
                },
            )
