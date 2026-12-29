from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.application import ApplicationRuntime
from core.environment.postgresql import WindowsPostgreSQLAdapter
from core.environment.services import (
    ManagedServiceSpec,
    ServiceInspection,
    ServiceManager,
    ServiceOperationResult,
    ServiceRegistry,
)


class PostgreSQLAdapter:
    identifier = "postgresql"

    def __init__(self, *, state: str = "stopped", healthy: bool = False):
        self.state = state
        self.healthy = healthy
        self.start_calls = 0

    def inspect(self):
        return ServiceInspection(
            self.identifier,
            self.state,
            "frankenstein_managed",
            active=self.state == "ready",
            healthy=self.healthy,
        )

    def health_check(self):
        return self.inspect()

    def start(self):
        self.start_calls += 1
        self.state = "ready"
        self.healthy = True
        return ServiceOperationResult(
            self.identifier, True, "ready", changed=True,
        )

    def install(self):
        raise AssertionError("Activation must not install PostgreSQL.")

    def stop(self):
        raise AssertionError("Activation must not stop PostgreSQL.")


def _runtime(adapter, *, orchestration=True):
    manager = ServiceManager(
        ServiceRegistry((
            ManagedServiceSpec(
                "postgresql",
                "PostgreSQL",
                optional=True,
                default_install=True,
                persistence="persistent",
            ),
        )),
        {"postgresql": adapter},
    )
    return ApplicationRuntime(
        environment=SimpleNamespace(services=manager),
        context=object(),
        orchestration=object() if orchestration else None,
    )


def test_application_activation_starts_stopped_managed_postgresql():
    adapter = PostgreSQLAdapter()
    runtime = _runtime(adapter)

    results = runtime.start_required_services()

    assert len(results) == 1
    assert results[0].success is True
    assert results[0].changed is True
    assert adapter.start_calls == 1
    assert runtime.environment.services.health_check("postgresql").healthy is True
    assert "Required service postgresql is ready." in runtime.diagnostics


def test_application_activation_reuses_healthy_postgresql_without_restart():
    adapter = PostgreSQLAdapter(state="ready", healthy=True)
    runtime = _runtime(adapter)

    results = runtime.start_required_services()

    assert len(results) == 1
    assert results[0].success is True
    assert results[0].changed is False
    assert adapter.start_calls == 0


def test_application_without_database_orchestration_does_not_start_postgresql():
    adapter = PostgreSQLAdapter()
    runtime = _runtime(adapter, orchestration=False)

    assert runtime.start_required_services() == ()
    assert adapter.start_calls == 0


def test_application_activation_fails_closed_when_postgresql_cannot_start():
    class BrokenAdapter(PostgreSQLAdapter):
        def start(self):
            self.start_calls += 1
            self.state = "degraded"
            self.healthy = False
            return ServiceOperationResult(
                self.identifier,
                False,
                "degraded",
                "Startup failed.",
                changed=False,
            )

    adapter = BrokenAdapter()
    runtime = _runtime(adapter)

    try:
        runtime.start_required_services()
    except RuntimeError as exc:
        assert "Required service 'postgresql' is not ready" in str(exc)
    else:
        raise AssertionError("Application activation must fail when PostgreSQL is unavailable.")

    assert adapter.start_calls == 1



@pytest.mark.parametrize(
    ("image_path", "expected"),
    [
        ("{managed}/18/bin/postgres.exe", True),
        ('"{managed}/18/bin/postgres.exe" -D "{data}"', True),
        ("{sibling}/18/bin/postgres.exe", False),
        ("{outside}/postgres.exe", False),
    ],
)
def test_postgresql_service_ownership_uses_executable_path_boundary(
    tmp_path, monkeypatch, image_path, expected
):
    local_app_data = tmp_path / "LocalAppData"
    managed = (
        local_app_data / "Frankenstein" / "runtime" / "postgresql"
    )
    sibling = managed.with_name("postgresql-unrelated")
    outside = tmp_path / "OtherRuntime"
    data = local_app_data / "Frankenstein" / "data" / "postgresql" / "18"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app_data))

    rendered = image_path.format(
        managed=managed,
        sibling=sibling,
        outside=outside,
        data=data,
    )

    assert WindowsPostgreSQLAdapter._is_managed(rendered) is expected
