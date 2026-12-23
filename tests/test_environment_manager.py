from __future__ import annotations

import pytest

from core.environment.integrations import (
    IntegrationRegistry,
    IntegrationSpec,
)
from core.environment.models import DependencySpec
from core.environment.services import (
    ManagedServiceSpec,
    ServiceInspection,
    ServiceManager,
    ServiceOperationResult,
    ServiceRegistry,
)


class FakeServiceAdapter:
    def __init__(self, identifier: str, inspection: ServiceInspection) -> None:
        self.identifier = identifier
        self.inspection = inspection
        self.install_calls = 0
        self.start_calls = 0
        self.stop_calls = 0
        self.health_calls = 0

    def inspect(self) -> ServiceInspection:
        return self.inspection

    def install(self) -> ServiceOperationResult:
        self.install_calls += 1
        self.inspection = ServiceInspection(
            self.identifier, "installed", "frankenstein_managed"
        )
        return ServiceOperationResult(
            self.identifier, True, "installed", changed=True
        )

    def start(self) -> ServiceOperationResult:
        self.start_calls += 1
        self.inspection = ServiceInspection(
            self.identifier, "ready", "frankenstein_managed",
            active=True, healthy=True,
        )
        return ServiceOperationResult(
            self.identifier, True, "ready", changed=True
        )

    def stop(self) -> ServiceOperationResult:
        self.stop_calls += 1
        self.inspection = ServiceInspection(
            self.identifier, "stopped", "frankenstein_managed",
            active=False, healthy=False,
        )
        return ServiceOperationResult(
            self.identifier, True, "stopped", changed=True
        )

    def health_check(self) -> ServiceInspection:
        self.health_calls += 1
        return self.inspection


def _manager(
    *,
    ownership: str = "frankenstein_managed",
    state: str = "installed",
    persistence: str = "on_demand",
) -> tuple[ServiceManager, FakeServiceAdapter]:
    spec = ManagedServiceSpec(
        "sample-service",
        "Sample service",
        persistence=persistence,
    )
    adapter = FakeServiceAdapter(
        "sample-service",
        ServiceInspection(
            "sample-service",
            state,
            ownership,
            active=state == "ready",
            healthy=state == "ready",
        ),
    )
    return (
        ServiceManager(ServiceRegistry((spec,)), {"sample-service": adapter}),
        adapter,
    )


def test_dependency_spec_exposes_exact_requirement() -> None:
    spec = DependencySpec(
        "sample-dependency",
        "sample-package",
        "sample_package",
        ">=1.2,<2",
    )

    assert spec.requirement == "sample-package>=1.2,<2"


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"identifier": "Bad_ID"}, "identifier"),
        ({"distribution": "bad package"}, "distribution"),
        ({"import_name": "not-valid!"}, "import"),
        ({"version_specifier": "latest"}, "version"),
        ({"install_timeout_seconds": 1}, "timeout"),
        ({"constraints": ("not a requirement",)}, "constraint"),
    ],
)
def test_dependency_spec_rejects_malformed_requirements(kwargs, message) -> None:
    values = {
        "identifier": "sample-dependency",
        "distribution": "sample-package",
        "import_name": "sample_package",
    }
    values.update(kwargs)

    with pytest.raises(ValueError, match=message):
        DependencySpec(**values)


def test_integration_registry_deduplicates_dependency_definitions() -> None:
    dependency = DependencySpec(
        "shared-dependency", "shared-package", "shared_package"
    )
    registry = IntegrationRegistry((
        IntegrationSpec(
            "integration-a", "Integration A", "A", "python_package",
            dependencies=(dependency,),
        ),
        IntegrationSpec(
            "integration-b", "Integration B", "B", "python_package",
            dependencies=(dependency,),
        ),
    ))

    assert registry.dependencies_for() == (dependency,)
    assert registry.dependencies_for(("integration-b",)) == (dependency,)


def test_service_manager_reuses_healthy_existing_service_without_starting() -> None:
    manager, adapter = _manager(state="ready")

    result = manager.start("sample-service")

    assert result.success is True
    assert result.changed is False
    assert result.state == "ready"
    assert adapter.start_calls == 0


def test_service_manager_starts_installed_frankenstein_owned_service() -> None:
    manager, adapter = _manager()

    result = manager.start("sample-service")

    assert result.success is True
    assert result.changed is True
    assert result.state == "ready"
    assert adapter.start_calls == 1


def test_service_manager_reuses_ready_user_owned_service_but_never_starts_it() -> None:
    manager, adapter = _manager(
        ownership="user_owned",
        state="ready",
    )

    result = manager.start("sample-service")

    assert result.success is True
    assert result.changed is False
    assert result.diagnostic == "Existing user-owned service reused."
    assert adapter.start_calls == 0


def test_service_manager_refuses_to_start_stopped_user_owned_service() -> None:
    manager, adapter = _manager(
        ownership="user_owned",
        state="stopped",
    )

    with pytest.raises(PermissionError, match="user-owned"):
        manager.start("sample-service")

    assert adapter.start_calls == 0


def test_service_manager_refuses_to_stop_non_frankenstein_owned_service() -> None:
    manager, adapter = _manager(
        ownership="system_managed",
        state="ready",
    )

    with pytest.raises(PermissionError, match="Only Frankenstein-managed"):
        manager.stop("sample-service")

    assert adapter.stop_calls == 0


def test_service_manager_refuses_automatic_stop_for_persistent_service() -> None:
    manager, adapter = _manager(
        ownership="frankenstein_managed",
        state="ready",
        persistence="persistent",
    )

    with pytest.raises(PermissionError, match="Persistent services"):
        manager.stop("sample-service")

    assert adapter.stop_calls == 0


def test_service_manager_requires_explicit_adapter_for_lifecycle_operations() -> None:
    manager = ServiceManager(
        registry=ServiceRegistry((
            ManagedServiceSpec("sample-service", "Sample service"),
        )),
    )

    inspection = manager.inspect("sample-service")
    assert inspection.state == "unknown"

    with pytest.raises(RuntimeError, match="No service adapter"):
        manager.start("sample-service")


def test_service_manager_rejects_adapter_identity_mismatch() -> None:
    adapter = FakeServiceAdapter(
        "other-service",
        ServiceInspection("other-service", "installed"),
    )
    manager = ServiceManager(
        registry=ServiceRegistry((
            ManagedServiceSpec("sample-service", "Sample service"),
        )),
        adapters={"sample-service": adapter},
    )

    with pytest.raises(ValueError, match="mismatched identifier"):
        manager.inspect("sample-service")


def test_service_registry_returns_deterministic_order() -> None:
    registry = ServiceRegistry((
        ManagedServiceSpec("zeta", "Zeta"),
        ManagedServiceSpec("alpha", "Alpha"),
    ))

    assert tuple(item.identifier for item in registry.list_all()) == (
        "alpha", "zeta"
    )


def test_service_diagnostics_continue_after_missing_adapter() -> None:
    registry = ServiceRegistry((
        ManagedServiceSpec("alpha", "Alpha"),
        ManagedServiceSpec("beta", "Beta"),
    ))
    adapter = FakeServiceAdapter(
        "alpha",
        ServiceInspection("alpha", "ready", "frankenstein_managed",
                          active=True, healthy=True),
    )
    manager = ServiceManager(registry, {"alpha": adapter})

    results = manager.diagnose_services()

    assert tuple(item.identifier for item in results) == ("alpha", "beta")
    assert results[0].state == "ready"
    assert results[1].state == "unknown"
    assert "No platform service adapter" in results[1].diagnostic


def test_service_diagnostics_sanitize_adapter_health_check_failure() -> None:
    class BrokenAdapter(FakeServiceAdapter):
        def health_check(self):
            raise OSError("sensitive path or configuration detail")

    adapter = BrokenAdapter(
        "sample-service",
        ServiceInspection("sample-service", "installed"),
    )
    manager = ServiceManager(
        ServiceRegistry((
            ManagedServiceSpec("sample-service", "Sample service"),
        )),
        {"sample-service": adapter},
    )

    results = manager.diagnose_services()

    assert len(results) == 1
    assert results[0].state == "failed"
    assert results[0].diagnostic == "Health check failed: OSError."
    assert "sensitive path" not in results[0].diagnostic


def test_service_manager_rejects_success_without_expected_state() -> None:
    class LyingAdapter(FakeServiceAdapter):
        def start(self):
            self.start_calls += 1
            return ServiceOperationResult(self.identifier, True, "installed", changed=True)

    adapter = LyingAdapter("sample-service", ServiceInspection("sample-service", "installed", "frankenstein_managed"))
    manager = ServiceManager(ServiceRegistry((ManagedServiceSpec("sample-service", "Sample service"),)), {"sample-service": adapter})
    with pytest.raises(RuntimeError, match="without reaching 'ready'"):
        manager.start("sample-service")


def test_service_manager_rejects_install_success_without_install_state() -> None:
    class LyingAdapter(FakeServiceAdapter):
        def install(self):
            self.install_calls += 1
            return ServiceOperationResult(self.identifier, True, "not_installed", changed=True)

    adapter = LyingAdapter("sample-service", ServiceInspection("sample-service", "not_installed", "unknown"))
    manager = ServiceManager(ServiceRegistry((ManagedServiceSpec("sample-service", "Sample service"),)), {"sample-service": adapter})
    with pytest.raises(RuntimeError, match="without reaching 'installed'"):
        manager.install("sample-service")


def test_environment_diagnostic_snapshot_is_read_only_and_complete(tmp_path) -> None:
    from core.environment.manager import EnvironmentManager

    registry = IntegrationRegistry(())
    services = ServiceRegistry((ManagedServiceSpec("sample-service", "Sample service"),))
    manager = EnvironmentManager(
        runtime_root=tmp_path,
        registry=registry,
        service_registry=services,
    )

    snapshot = manager.diagnose_environment()

    assert snapshot.dependencies == ()
    assert snapshot.integrations == ()
    assert len(snapshot.services) == 1
    assert snapshot.services[0].state == "unknown"
    assert snapshot.closed is False
    assert manager._closed is False


def test_runtime_inspection_error_does_not_expose_exception_text(tmp_path) -> None:
    from core.environment.manager import EnvironmentManager
    from core.environment.integrations import IntegrationSpec

    class BrokenRuntime:
        def inspect(self):
            raise OSError("C:/private/secret-config.json")
        def activate(self):
            pass
        def deactivate(self):
            pass

    registry = IntegrationRegistry((IntegrationSpec(
        "sample-integration", "Sample", "Sample", "external_tool",
    ),))
    manager = EnvironmentManager(
        runtime_root=tmp_path,
        registry=registry,
        runtime_adapters={"sample-integration": BrokenRuntime()},
        service_registry=ServiceRegistry(()),
    )

    snapshot = manager.diagnose_environment()

    assert "OSError" in snapshot.integrations[0].diagnostic
    assert "secret-config" not in snapshot.integrations[0].diagnostic


def test_service_recovery_retries_only_explicit_transient_failures() -> None:
    class TransientAdapter(FakeServiceAdapter):
        def start(self):
            self.start_calls += 1
            if self.start_calls == 1:
                return ServiceOperationResult(
                    self.identifier, False, "installed", "transient failure", False,
                )
            self.inspection = ServiceInspection(
                self.identifier, "ready", "frankenstein_managed",
                active=True, healthy=True,
            )
            return ServiceOperationResult(
                self.identifier, True, "ready", changed=True,
            )

    adapter = TransientAdapter(
        "sample-service",
        ServiceInspection("sample-service", "installed", "frankenstein_managed"),
    )
    manager = ServiceManager(
        ServiceRegistry((ManagedServiceSpec("sample-service", "Sample service"),)),
        {"sample-service": adapter},
    )

    result = manager.recover("sample-service", max_attempts=2)

    assert result.success is True
    assert result.state == "ready"
    assert adapter.start_calls == 2
    assert adapter.stop_calls == 0


def test_service_recovery_never_restarts_after_failed_readiness() -> None:
    class UnhealthyAdapter(FakeServiceAdapter):
        def start(self):
            self.start_calls += 1
            self.inspection = ServiceInspection(
                self.identifier, "degraded", "frankenstein_managed",
                active=True, healthy=False,
            )
            return ServiceOperationResult(self.identifier, True, "ready", changed=True)

        def health_check(self):
            self.health_calls += 1
            return self.inspection

    adapter = UnhealthyAdapter(
        "sample-service",
        ServiceInspection("sample-service", "installed", "frankenstein_managed"),
    )
    manager = ServiceManager(
        ServiceRegistry((ManagedServiceSpec("sample-service", "Sample service"),)),
        {"sample-service": adapter},
    )

    result = manager.recover("sample-service", max_attempts=3)

    assert result.success is False
    assert adapter.start_calls == 1
    assert adapter.stop_calls == 0


def test_service_recovery_rejects_user_owned_services() -> None:
    manager, adapter = _manager(ownership="user_owned", state="stopped")

    with pytest.raises(PermissionError, match="user-owned"):
        manager.recover("sample-service")

    assert adapter.start_calls == 0


def test_service_recovery_attempt_limit_is_bounded() -> None:
    manager, _ = _manager()

    with pytest.raises(ValueError, match="between 1 and 3"):
        manager.recover("sample-service", max_attempts=4)
