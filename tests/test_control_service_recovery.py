from datetime import datetime, timezone

import pytest

from core.control.contracts import ControlOperation
from core.control.recovery import (
    ControlOperationResolverRegistry,
    ManagedServiceOutcomeResolver,
    create_environment_operation_resolver_registry,
)
from core.environment.services import ServiceInspection


def _operation(operation_type="services.start", identifier="postgresql"):
    return ControlOperation(
        operation_id="op-service-1", operation_type=operation_type, state="running",
        submitted_at=datetime.now(timezone.utc),
        request_context={"identifier": identifier},
    )


class ServiceManager:
    def __init__(self, inspection):
        self.inspection = inspection
        self.calls = []

    def inspect(self, identifier):
        self.calls.append(("inspect", identifier))
        return self.inspection

    def health_check(self, identifier):
        self.calls.append(("health_check", identifier))
        return self.inspection


def test_start_resolver_requires_fresh_healthy_observation():
    manager = ServiceManager(ServiceInspection("postgresql", "ready", healthy=True))
    result = ManagedServiceOutcomeResolver(manager)(_operation())
    assert result.state == "succeeded"
    assert result.result == {
        "identifier": "postgresql", "observed_state": "ready", "healthy": True,
    }
    assert manager.calls == [("health_check", "postgresql")]


def test_start_resolver_confirms_known_unhealthy_state_as_failure():
    manager = ServiceManager(ServiceInspection("postgresql", "stopped", healthy=False))
    result = ManagedServiceOutcomeResolver(manager)(_operation())
    assert result.state == "failed"
    assert result.error.code == "service_not_ready"


def test_stop_resolver_uses_inspection_and_confirms_stopped_state():
    manager = ServiceManager(ServiceInspection("postgresql", "stopped"))
    result = ManagedServiceOutcomeResolver(manager)(_operation("services.stop"))
    assert result.state == "succeeded"
    assert manager.calls == [("inspect", "postgresql")]


def test_stop_resolver_does_not_claim_success_while_service_is_ready():
    manager = ServiceManager(ServiceInspection("postgresql", "ready", healthy=True))
    result = ManagedServiceOutcomeResolver(manager)(_operation("services.stop"))
    assert result.state == "failed"
    assert result.error.code == "service_not_stopped"


def test_service_resolver_leaves_transitional_or_unknown_state_unresolved():
    manager = ServiceManager(ServiceInspection("postgresql", "starting"))
    with pytest.raises(RuntimeError, match="ambiguous"):
        ManagedServiceOutcomeResolver(manager)(_operation())


def test_service_resolver_rejects_wrong_operation_type_and_missing_selector():
    resolver = ManagedServiceOutcomeResolver(
        ServiceManager(ServiceInspection("postgresql", "ready", healthy=True))
    )
    with pytest.raises(ValueError, match="unsupported operation type"):
        resolver(_operation("integrations.install"))
    with pytest.raises(RuntimeError, match="no valid managed-service selector"):
        resolver(_operation(identifier=""))


def test_service_resolver_rejects_path_like_persisted_selector_before_inspection():
    manager = ServiceManager(ServiceInspection("postgresql", "ready", healthy=True))
    with pytest.raises(RuntimeError, match="no valid managed-service selector"):
        ManagedServiceOutcomeResolver(manager)(_operation(identifier="C:/private/service"))
    assert manager.calls == []


def test_service_resolver_rejects_mismatched_observation_identity():
    resolver = ManagedServiceOutcomeResolver(
        ServiceManager(ServiceInspection("other-service", "ready", healthy=True))
    )
    with pytest.raises(RuntimeError, match="mismatched identifier"):
        resolver(_operation())


def test_ready_but_explicitly_unhealthy_service_is_a_confirmed_failure():
    manager = ServiceManager(ServiceInspection("postgresql", "ready", healthy=False))
    result = ManagedServiceOutcomeResolver(manager)(_operation())
    assert result.state == "failed"
    assert result.error.code == "service_not_ready"


def test_transitional_stop_state_remains_unresolved():
    manager = ServiceManager(ServiceInspection("postgresql", "stopping"))
    with pytest.raises(RuntimeError, match="ambiguous"):
        ManagedServiceOutcomeResolver(manager)(_operation("services.stop"))


def test_registry_composes_same_service_resolver_for_exact_lifecycle_types():
    manager = ServiceManager(ServiceInspection("postgresql", "ready", healthy=True))
    resolver = ManagedServiceOutcomeResolver(manager)
    registry = ControlOperationResolverRegistry({
        "services.start": resolver,
        "services.recover": resolver,
        "services.stop": resolver,
    })
    result = registry(_operation("services.recover"))
    assert result.state == "succeeded"


def test_environment_resolver_composition_registers_only_supported_mutations():
    class Environment:
        services = ServiceManager(ServiceInspection("postgresql", "ready", healthy=True))

        def inspect_integration(self, identifier):
            from core.environment.integrations import IntegrationStatus
            return IntegrationStatus(identifier, True, installed=True)

        def list_integrations(self):
            return ()

    registry = create_environment_operation_resolver_registry(Environment())
    assert registry.operation_types == (
        "integrations.install", "services.recover", "services.start", "services.stop",
    )
    assert registry(_operation()).state == "succeeded"
