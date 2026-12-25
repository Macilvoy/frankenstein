from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Protocol


@dataclass(frozen=True)
class ManagedServiceSpec:
    """Declarative definition of an externally managed service."""

    identifier: str
    display_name: str
    optional: bool = True
    default_install: bool = True
    persistence: str = "persistent"
    platforms: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            not isinstance(self.identifier, str)
            or not self.identifier
            or self.identifier.strip() != self.identifier
            or not self.identifier.replace("-", "").replace("_", "").isalnum()
        ):
            raise ValueError("Invalid service identifier.")

        if not isinstance(self.display_name, str) or not self.display_name.strip():
            raise ValueError("Service display name is required.")

        if self.persistence not in {"persistent", "application", "on_demand"}:
            raise ValueError("Unsupported service persistence policy.")

        if not isinstance(self.optional, bool) or not isinstance(
            self.default_install, bool
        ):
            raise TypeError("Service policy flags must be booleans.")

        if not isinstance(self.platforms, tuple):
            raise TypeError("platforms must be a tuple.")


@dataclass(frozen=True)
class ServiceInspection:
    """Observed service state. Unknown properties remain None."""

    identifier: str
    state: str
    ownership: str = "unknown"
    version: str | None = None
    executable_path: str | None = None
    data_path: str | None = None
    active: bool | None = None
    healthy: bool | None = None
    diagnostic: str = ""

    def __post_init__(self) -> None:
        allowed_states = {
            "not_installed",
            "installed",
            "stopped",
            "starting",
            "ready",
            "degraded",
            "unhealthy",
            "failed",
            "stopping",
            "unknown",
        }
        if self.state not in allowed_states:
            raise ValueError("Invalid service state.")

        if self.ownership not in {
            "user_owned",
            "system_managed",
            "frankenstein_managed",
            "unknown",
        }:
            raise ValueError("Invalid service ownership classification.")


@dataclass(frozen=True)
class ServiceOperationResult:
    """Result of a service lifecycle operation."""

    identifier: str
    success: bool
    state: str
    diagnostic: str = ""
    changed: bool = False


class ManagedServiceAdapter(Protocol):
    """Platform-specific implementation of a managed service."""

    def inspect(self) -> ServiceInspection:
        ...

    def install(self) -> ServiceOperationResult:
        ...

    def start(self) -> ServiceOperationResult:
        ...

    def stop(self) -> ServiceOperationResult:
        ...

    def health_check(self) -> ServiceInspection:
        ...


class ServiceRegistry:
    """Deterministic registry of external service definitions."""

    def __init__(
        self,
        services: tuple[ManagedServiceSpec, ...] = (),
    ) -> None:
        self._services: dict[str, ManagedServiceSpec] = {}
        for service in services:
            self.register(service)

    def register(self, service: ManagedServiceSpec) -> None:
        if not isinstance(service, ManagedServiceSpec):
            raise TypeError("Expected ManagedServiceSpec.")

        key = service.identifier.casefold()
        if key in self._services:
            raise ValueError(
                f"Service already registered: {service.identifier}"
            )
        self._services[key] = service

    def get(self, identifier: str) -> ManagedServiceSpec:
        try:
            return self._services[identifier.casefold()]
        except KeyError as exc:
            raise KeyError(f"Unknown managed service: {identifier}") from exc

    def list_all(self) -> tuple[ManagedServiceSpec, ...]:
        return tuple(
            self._services[key] for key in sorted(self._services)
        )

    def default_install_candidates(self) -> tuple[ManagedServiceSpec, ...]:
        return tuple(
            item for item in self.list_all() if item.default_install
        )


class ServiceManager:
    """Coordinate service lifecycle without owning adapter internals.

    Adapters are responsible for platform-specific operations.
    User-owned services must never be stopped or modified automatically.
    """

    def __init__(
        self,
        registry: ServiceRegistry | None = None,
        adapters: Mapping[str, ManagedServiceAdapter] | None = None,
    ) -> None:
        self.registry = registry or ServiceRegistry()
        self._adapters: dict[str, ManagedServiceAdapter] = {}

        for identifier, adapter in (adapters or {}).items():
            spec = self.registry.get(identifier)

            for method in (
                "inspect",
                "install",
                "start",
                "stop",
                "health_check",
            ):
                if not callable(getattr(adapter, method, None)):
                    raise TypeError(
                        f"Service adapter {identifier} lacks {method}()."
                    )

            self._adapters[spec.identifier.casefold()] = adapter

    def register_adapter(
        self,
        identifier: str,
        adapter: ManagedServiceAdapter,
    ) -> None:
        spec = self.registry.get(identifier)
        key = spec.identifier.casefold()

        if key in self._adapters:
            raise ValueError(f"Service adapter already registered: {identifier}")

        for method in (
            "inspect",
            "install",
            "start",
            "stop",
            "health_check",
        ):
            if not callable(getattr(adapter, method, None)):
                raise TypeError(
                    f"Service adapter {identifier} lacks {method}()."
                )

        self._adapters[key] = adapter

    def get_adapter(self, identifier: str) -> ManagedServiceAdapter | None:
        spec = self.registry.get(identifier)
        return self._adapters.get(spec.identifier.casefold())

    def list_services(self) -> tuple[ManagedServiceSpec, ...]:
        return self.registry.list_all()

    def inspect(self, identifier: str) -> ServiceInspection:
        spec = self.registry.get(identifier)
        adapter = self.get_adapter(spec.identifier)

        if adapter is None:
            return ServiceInspection(
                identifier=spec.identifier,
                state="unknown",
                diagnostic="No platform service adapter is registered.",
            )

        result = adapter.inspect()
        if not isinstance(result, ServiceInspection):
            raise TypeError("Service adapter inspect() returned an invalid result.")

        if result.identifier.casefold() != spec.identifier.casefold():
            raise ValueError("Service adapter returned a mismatched identifier.")

        return result

    def install(self, identifier: str) -> ServiceOperationResult:
        spec = self.registry.get(identifier)
        adapter = self._require_adapter(spec.identifier)

        current = self.inspect(spec.identifier)
        if current.state in {"installed", "stopped", "ready"}:
            return ServiceOperationResult(
                spec.identifier,
                True,
                current.state,
                "Existing installation reused; no changes made.",
                False,
            )

        if current.state not in {"not_installed"}:
            raise RuntimeError(
                "Installation refused: service ownership or health "
                "requires inspection. " + current.diagnostic
            )

        result = adapter.install()
        return self._validate_operation(spec, result, expected_state="installed")

    def start(self, identifier: str) -> ServiceOperationResult:
        spec = self.registry.get(identifier)
        adapter = self._require_adapter(spec.identifier)

        current = self.inspect(spec.identifier)

        if current.ownership == "user_owned":
            if current.state == "ready":
                return ServiceOperationResult(
                    spec.identifier,
                    True,
                    "ready",
                    "Existing user-owned service reused.",
                    False,
                )
            raise PermissionError(
                "Refusing to start or modify a user-owned service automatically."
            )

        if current.state == "ready" and current.healthy is True:
            return ServiceOperationResult(
                spec.identifier,
                True,
                "ready",
                "Service already healthy.",
                False,
            )

        if current.state not in {"installed", "stopped", "degraded"}:
            raise RuntimeError(
                f"Service cannot be started from state {current.state!r}."
            )

        result = adapter.start()
        return self._validate_operation(spec, result, expected_state="ready")

    def recover(
        self,
        identifier: str,
        *,
        max_attempts: int = 2,
    ) -> ServiceOperationResult:
        """Retry transient startup failures without destructive restart actions.

        Only explicit unsuccessful adapter results are retried. Exceptions and
        failed readiness checks stop recovery immediately; this method never
        stops or kills a running service as an implicit recovery step.
        """
        if isinstance(max_attempts, bool) or not isinstance(max_attempts, int):
            raise TypeError("max_attempts must be an integer.")
        if not 1 <= max_attempts <= 3:
            raise ValueError("max_attempts must be between 1 and 3.")

        spec = self.registry.get(identifier)
        current = self.inspect(spec.identifier)
        if current.ownership == "user_owned":
            raise PermissionError("Automatic recovery is not allowed for user-owned services.")
        if current.state == "ready" and current.healthy is True:
            return ServiceOperationResult(
                spec.identifier, True, "ready", "Service already healthy.", False,
            )
        if current.state not in {"installed", "stopped", "degraded"}:
            raise RuntimeError(
                f"Service cannot be recovered from state {current.state!r}."
            )

        changed = False
        for attempt in range(1, max_attempts + 1):
            try:
                result = self.start(spec.identifier)
            except Exception as exc:
                return ServiceOperationResult(
                    spec.identifier, False, current.state,
                    f"Recovery stopped after {type(exc).__name__}; no further attempt was made.",
                    changed,
                )
            changed = changed or result.changed
            if result.success:
                try:
                    observed = self.health_check(spec.identifier)
                except Exception as exc:
                    return ServiceOperationResult(
                        spec.identifier, False, current.state,
                        f"Readiness verification failed: {type(exc).__name__}.",
                        changed,
                    )
                if observed.state == "ready" and observed.healthy is True:
                    return result
                return ServiceOperationResult(
                    spec.identifier, False, observed.state,
                    "Startup reported success but readiness was not confirmed; no automatic restart was attempted.",
                    changed,
                )

            try:
                current = self.inspect(spec.identifier)
            except Exception as exc:
                return ServiceOperationResult(
                    spec.identifier, False, "unknown",
                    f"Recovery inspection failed: {type(exc).__name__}.",
                    changed,
                )
            if current.state not in {"installed", "stopped", "degraded"}:
                break

        return ServiceOperationResult(
            spec.identifier, False, current.state,
            f"Bounded startup recovery exhausted after {min(attempt, max_attempts)} attempt(s).",
            changed,
        )

    def stop(self, identifier: str) -> ServiceOperationResult:
        spec = self.registry.get(identifier)
        adapter = self._require_adapter(spec.identifier)
        current = self.inspect(spec.identifier)

        if current.ownership != "frankenstein_managed":
            raise PermissionError(
                "Only Frankenstein-managed services may be stopped "
                "through automatic lifecycle operations."
            )

        if spec.persistence == "persistent":
            raise PermissionError(
                "Persistent services are not stopped when an application "
                "session closes. Explicit administrative authorization "
                "is required."
            )

        if current.state in {"stopped", "not_installed"}:
            return ServiceOperationResult(
                spec.identifier,
                True,
                current.state,
                "Service is already stopped.",
                False,
            )

        result = adapter.stop()
        return self._validate_operation(spec, result, expected_state="stopped")

    def health_check(self, identifier: str) -> ServiceInspection:
        spec = self.registry.get(identifier)
        adapter = self._require_adapter(spec.identifier)

        result = adapter.health_check()
        if not isinstance(result, ServiceInspection):
            raise TypeError(
                "Service adapter health_check() returned an invalid result."
            )

        if result.identifier.casefold() != spec.identifier.casefold():
            raise ValueError(
                "Service adapter returned a mismatched identifier."
            )

        return result

    def diagnose_services(self) -> tuple[ServiceInspection, ...]:
        """Return deterministic health results for all registered services.

        Missing adapters are reported as unknown. Adapter exceptions are
        isolated to the affected service and sanitized to the exception type,
        so one optional integration cannot hide other service states.
        """
        results: list[ServiceInspection] = []
        for spec in self.registry.list_all():
            if self.get_adapter(spec.identifier) is None:
                results.append(ServiceInspection(
                    identifier=spec.identifier,
                    state="unknown",
                    diagnostic="No platform service adapter is registered.",
                ))
                continue
            try:
                inspection = self.health_check(spec.identifier)
            except Exception as exc:
                results.append(ServiceInspection(
                    identifier=spec.identifier,
                    state="failed",
                    diagnostic=f"Health check failed: {type(exc).__name__}.",
                ))
                continue
            results.append(inspection)
        return tuple(results)

    def _require_adapter(self, identifier: str) -> ManagedServiceAdapter:
        adapter = self.get_adapter(identifier)
        if adapter is None:
            raise RuntimeError(
                f"No service adapter is registered for {identifier}."
            )
        return adapter

    @staticmethod
    def _validate_operation(
        spec: ManagedServiceSpec,
        result: ServiceOperationResult,
        *,
        expected_state: str,
    ) -> ServiceOperationResult:
        if not isinstance(result, ServiceOperationResult):
            raise TypeError(
                "Service adapter returned an invalid operation result."
            )

        if result.identifier.casefold() != spec.identifier.casefold():
            raise ValueError(
                "Service adapter returned a mismatched identifier."
            )

        if result.success and result.state != expected_state:
            raise RuntimeError(
                f"Service adapter reported success without reaching {expected_state!r}."
            )
        return result


POSTGRESQL_SERVICE = ManagedServiceSpec(
    identifier="postgresql",
    display_name="PostgreSQL",
    optional=True,
    default_install=True,
    persistence="persistent",
    platforms=("windows", "linux", "darwin"),
)


def create_default_service_registry() -> ServiceRegistry:
    """Return the platform's default managed-service definitions."""
    return ServiceRegistry(services=(POSTGRESQL_SERVICE,))
