from __future__ import annotations

from integrations.contracts import (
    AvailabilityStatus,
    ExecutionCompatibility,
    HarnessDescriptor,
    HarnessInspection,
    ModelDescriptor,
)
from integrations.registry import HarnessRegistry, HarnessSpec
from core.application import ApplicationRuntime


class _Adapter:
    identifier = "omp"

    def inspect(self):
        return HarnessInspection(
            descriptor=HarnessDescriptor(
                identifier="omp",
                display_name="Oh My Pi",
                availability=AvailabilityStatus.AVAILABLE,
            ),
            availability=AvailabilityStatus.AVAILABLE,
        )

    def start(self, request):
        raise NotImplementedError

    def get_result(self, execution_id):
        raise NotImplementedError

    def cancel(self, execution_id):
        raise NotImplementedError


class _DiscoveryProvider:
    harness_id = "omp"

    def list_models(self, harness_id):
        assert harness_id == "omp"
        return (ModelDescriptor(
            identifier="local/qwen",
            provider="local",
            context_window=65536,
        ),)

    def resolve(self, harness, model):
        return ExecutionCompatibility(
            harness_id=harness.descriptor.identifier,
            model_id=model.identifier,
            provider_id=model.provider,
            compatible=True,
        )


def test_application_runtime_exposes_lazy_capability_discovery(monkeypatch):
    monkeypatch.setattr(
        "integrations.model_discovery.OmpModelDiscoveryProvider",
        _DiscoveryProvider,
    )
    registry = HarnessRegistry(
        specs=(HarnessSpec("omp", "Oh My Pi"),),
        adapters=(_Adapter(),),
    )
    runtime = ApplicationRuntime(
        environment=object(),
        context=object(),
        harness_registry=registry,
    )

    inventory = runtime.discover_capabilities()

    assert len(inventory.targets) == 1
    assert inventory.targets[0].model.identifier == "local/qwen"
    assert inventory.targets[0].model.context_window == 65536


def test_application_runtime_rejects_capability_discovery_after_close():
    runtime = ApplicationRuntime(
        environment=object(),
        context=object(),
        harness_registry=HarnessRegistry(),
        _closed=True,
    )

    try:
        runtime.discover_capabilities()
    except RuntimeError as exc:
        assert "closed" in str(exc)
    else:
        raise AssertionError("expected closed runtime to reject discovery")


def test_application_runtime_requires_harness_registry_for_discovery():
    runtime = ApplicationRuntime(
        environment=object(),
        context=object(),
        harness_registry=None,
    )

    try:
        runtime.discover_capabilities()
    except RuntimeError as exc:
        assert "registry" in str(exc)
    else:
        raise AssertionError("expected missing registry to reject discovery")



def test_application_runtime_composes_task_preparation_coordinator():
    from core.orchestrator.preparation import TaskPreparationCoordinator

    class Analyzer:
        def analyze(self, request):
            raise NotImplementedError

    runtime = ApplicationRuntime(
        environment=object(),
        context=object(),
        harness_registry=HarnessRegistry(),
        orchestration=object(),
    )
    coordinator = runtime.create_task_preparation_coordinator(
        analyzer=Analyzer(),
        routing_profiles=(),
        roles=(),
    )
    assert isinstance(coordinator, TaskPreparationCoordinator)

def test_application_worker_service_forwards_startup_recovery(monkeypatch):
    import core.application as application_module

    recovery = lambda: None
    captured = {}

    class Service:
        def __init__(self, worker, **kwargs):
            captured["worker"] = worker
            captured.update(kwargs)

    runtime = ApplicationRuntime(environment=object(), context=object())
    worker = object()
    monkeypatch.setattr(runtime, "create_harness_worker", lambda **_kwargs: worker)
    monkeypatch.setattr(runtime, "start_required_services", lambda: ())
    monkeypatch.setattr(application_module, "WorkerService", Service)

    service = runtime.create_worker_service(
        worker_id="worker-test",
        startup_recovery=recovery,
    )

    assert isinstance(service, Service)
    assert captured["worker"] is worker
    assert captured["startup_recovery"] is recovery
