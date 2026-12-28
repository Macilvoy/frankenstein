import shutil
from pathlib import Path

import pytest
import yaml

from core.application import ApplicationRuntime
from core.context import ContextEngine, ContextRequest
from core.projects.location_registry import ProjectLocationRegistry


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "docs" / "examples" / "project-configs"


class StubEnvironment:
    def close(self):
        pass


def prepare_project(tmp_path, name="project-one"):
    project_dir = tmp_path / name
    shutil.copytree(EXAMPLES / "sample-project", project_dir)

    lock = {
        "schema_version": 1,
        "lock_version": 1,
        "generated_by": "context-application-test",
        "resources": [
            {
                "id": "core.safety-baseline",
                "type": "instruction",
                "version": "1.0.0",
                "source": "builtin",
            },
            {
                "id": "workflow.python-development",
                "type": "workflow",
                "version": "1.0.0",
                "source": "builtin",
            },
        ],
    }

    lock_path = project_dir / ".frankenstein" / "resource-lock.yaml"
    lock_path.write_text(
        yaml.safe_dump(lock, sort_keys=False),
        encoding="utf-8",
    )
    return project_dir


def make_application(tmp_path, registry, *, task_repository=None, task_resource_store=None):
    global_root = tmp_path / "global"
    global_root.mkdir()

    return ApplicationRuntime(
        environment=StubEnvironment(),
        context=ContextEngine(),
        location_registry=registry,
        builtin_resource_root=ROOT / "resources",
        global_resource_root=global_root,
        task_repository=task_repository,
        task_resource_store=task_resource_store,
    )


def test_application_builds_context_for_verified_checkout_with_metrics(tmp_path):
    project_dir = prepare_project(tmp_path)
    registry = ProjectLocationRegistry(
        registry_dir=tmp_path / "registry"
    )
    location = registry.register(project_dir)
    application = make_application(tmp_path, registry)

    try:
        outcome = application.build_context_with_metrics(
            ContextRequest(
                task_id="context-app-001",
                task_description="Update the project",
                project_id="sample-project",
                checkout_location_id=str(location.location_id),
            )
        )

        assert outcome.result.task_id == "context-app-001"
        assert outcome.result.project_id == "sample-project"
        assert outcome.result.checkout_location_id == str(location.location_id)
        assert outcome.metrics.task_id == "context-app-001"
        assert outcome.metrics.project_id == "sample-project"
        assert outcome.metrics.checkout_location_id == str(location.location_id)
        assert outcome.metrics.preparation_ms >= 0
    finally:
        application.close()


def test_application_rejects_conflicting_checkout_selection(tmp_path):
    first = prepare_project(tmp_path, "checkout-one")
    second = prepare_project(tmp_path, "checkout-two")

    registry = ProjectLocationRegistry(
        registry_dir=tmp_path / "registry"
    )
    first_location = registry.register(first)
    second_location = registry.register(second, make_active=False)
    application = make_application(tmp_path, registry)

    try:
        request = ContextRequest(
            task_id="context-app-002",
            task_description="Update the project",
            project_id="sample-project",
            checkout_location_id=str(first_location.location_id),
        )

        with pytest.raises(ValueError, match="conflicts"):
            application.build_context_with_metrics(
                request,
                location_id=second_location.location_id,
            )
    finally:
        application.close()



class StubServiceManager:
    def __init__(self, *, operation_success=True, inspection_state="ready", healthy=True):
        from core.environment.services import ServiceInspection, ServiceOperationResult

        self.operation_success = operation_success
        self.inspection_state = inspection_state
        self.healthy = healthy
        self.started = []
        self._inspection_type = ServiceInspection
        self._operation_type = ServiceOperationResult

    def start(self, identifier):
        self.started.append(identifier)
        return self._operation_type(
            identifier=identifier,
            success=self.operation_success,
            state=self.inspection_state,
            diagnostic="stub startup",
            changed=True,
        )

    def health_check(self, identifier):
        return self._inspection_type(
            identifier=identifier,
            state=self.inspection_state,
            ownership="frankenstein_managed",
            active=self.inspection_state == "ready",
            healthy=self.healthy,
            diagnostic="stub health",
        )


class StubManagedEnvironment(StubEnvironment):
    def __init__(self, service_manager):
        self.services = service_manager


def test_application_starts_only_services_required_by_configured_capabilities(tmp_path):
    service_manager = StubServiceManager()
    application = ApplicationRuntime(
        environment=StubManagedEnvironment(service_manager),
        context=ContextEngine(),
    )

    try:
        assert application.start_required_services() == ()
        assert service_manager.started == []

        # Explicit capability requirements are started and verified.
        results = application.start_required_services(("postgresql",))
        assert len(results) == 1
        assert service_manager.started == ["postgresql"]
        assert application.diagnostics[-1] == "Required service postgresql is ready."
    finally:
        application.close()


def test_application_refuses_to_continue_when_required_service_is_unhealthy():
    service_manager = StubServiceManager(
        inspection_state="degraded",
        healthy=False,
    )
    application = ApplicationRuntime(
        environment=StubManagedEnvironment(service_manager),
        context=ContextEngine(),
    )

    try:
        with pytest.raises(RuntimeError, match="not ready"):
            application.start_required_services(("postgresql",))
    finally:
        application.close()


def test_application_rejects_duplicate_required_service_ids():
    application = ApplicationRuntime(
        environment=StubManagedEnvironment(StubServiceManager()),
        context=ContextEngine(),
    )

    try:
        with pytest.raises(ValueError, match="unique"):
            application.start_required_services(("postgresql", "POSTGRESQL"))
    finally:
        application.close()



def test_application_automatically_starts_postgresql_when_orchestration_is_configured():
    service_manager = StubServiceManager()
    application = ApplicationRuntime(
        environment=StubManagedEnvironment(service_manager),
        context=ContextEngine(),
        orchestration=object(),
    )

    try:
        results = application.start_required_services()
        assert len(results) == 1
        assert service_manager.started == ["postgresql"]
    finally:
        application.close()


def test_create_application_wires_project_authorization_and_artifact_redactor(
    monkeypatch,
):
    from core.application import create_application

    resolver = object()
    captured = {}

    class TrustedArtifactRedactor:
        def redact_artifact(self, artifact, content):
            raise AssertionError("composition test must not execute redaction")

    redactor = TrustedArtifactRedactor()
    task_store = object()

    class StubContext:
        def __init__(self, **kwargs):
            pass

        def close(self):
            pass

    class StubRepository:
        def __init__(self, database, *, project_authorization_resolver=None):
            captured["repository_resolver"] = project_authorization_resolver

    class StubOrchestration:
        def __init__(self, **kwargs):
            captured["service_resolver"] = kwargs.get(
                "project_authorization_resolver"
            )

    class StubCoordinator:
        def __init__(self, **kwargs):
            captured["artifact_redactor"] = kwargs.get("artifact_redactor")

    monkeypatch.setattr("core.application.EnvironmentManager", lambda **kwargs: StubEnvironment())
    monkeypatch.setattr("core.application.ContextEngine", StubContext)
    monkeypatch.setattr("core.application.PostgresTaskRepository", StubRepository)
    monkeypatch.setattr("core.application.WorkerCoordinator", lambda database: object())
    monkeypatch.setattr("core.application.TaskControlService", lambda database: object())
    monkeypatch.setattr("core.application.OrchestrationService", StubOrchestration)
    monkeypatch.setattr("core.application.HarnessExecutionCoordinator", StubCoordinator)

    application = create_application(
        auto_activate_integrations=False,
        database_runtime=object(),
        project_authorization_resolver=resolver,
        artifact_redactor=redactor,
        task_resource_store=task_store,
    )
    try:
        assert application.project_authorization_resolver is resolver
        assert application.task_resource_store is task_store
        assert captured == {
            "repository_resolver": resolver,
            "service_resolver": resolver,
            "artifact_redactor": redactor,
        }
    finally:
        application.close()


def test_application_retention_inventory_automatically_includes_task_references(tmp_path):
    import hashlib

    from core.orchestrator.models import TaskResourceReference
    from core.resources.task_store import TaskResourceStore

    project_dir = prepare_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(project_dir)
    content = "Application-managed task resource."
    pin = TaskResourceReference(
        id="task.instructions",
        type="instruction",
        version="1.0.0",
        checksum=hashlib.sha256(content.encode("utf-8")).hexdigest(),
    )
    store = TaskResourceStore(tmp_path / "task-store")
    store.install("task-app-001", pin, content)

    class Repository:
        def __init__(self):
            self.calls = 0

        def list_task_resource_references(self):
            self.calls += 1
            return (("task-app-001", (pin,)),)

    repository = Repository()
    application = make_application(
        tmp_path,
        registry,
        task_repository=repository,
        task_resource_store=store,
    )

    try:
        inventory = application.resource_retention_inventory()

        assert repository.calls == 1
        assert inventory.complete
        assert len(inventory.task_references) == 1
        assert inventory.task_references[0].task_id == "task-app-001"
        assert inventory.safe_to_prune == ()
    finally:
        application.close()


def test_application_retention_inventory_fails_closed_when_task_store_is_not_configured(tmp_path):
    project_dir = prepare_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(project_dir)

    class Repository:
        def list_task_resource_references(self):
            return ()

    application = make_application(
        tmp_path,
        registry,
        task_repository=Repository(),
    )

    try:
        inventory = application.resource_retention_inventory()

        assert not inventory.complete
        assert any("requires both" in problem for problem in inventory.problems)
        assert inventory.safe_to_prune == ()
    finally:
        application.close()


def test_application_retention_inventory_fails_closed_when_task_repository_is_not_configured(tmp_path):
    from core.resources.task_store import TaskResourceStore

    project_dir = prepare_project(tmp_path)
    registry = ProjectLocationRegistry(registry_dir=tmp_path / "registry")
    registry.register(project_dir)
    application = make_application(
        tmp_path,
        registry,
        task_resource_store=TaskResourceStore(tmp_path / "task-store"),
    )

    try:
        inventory = application.resource_retention_inventory()

        assert not inventory.complete
        assert any("requires both" in problem for problem in inventory.problems)
        assert inventory.safe_to_prune == ()
    finally:
        application.close()



def test_worker_context_builder_receives_persisted_attempt():
    from integrations.worker import HarnessWorker

    captured = {}
    worker = object.__new__(HarnessWorker)

    def builder(task, *, events=(), attempt=None):
        captured.update(task=task, events=events, attempt=attempt)
        return "prepared"

    worker._context_builder = builder
    attempt = object()
    events = (object(),)

    result = worker._invoke_context_builder("task", events, attempt)

    assert result == "prepared"
    assert captured == {
        "task": "task",
        "events": events,
        "attempt": attempt,
    }


def test_worker_context_builder_preserves_legacy_signature():
    from integrations.worker import HarnessWorker

    worker = object.__new__(HarnessWorker)
    captured = {}

    def legacy_builder(task, *, events=()):
        captured.update(task=task, events=events)
        return "legacy"

    worker._context_builder = legacy_builder
    events = (object(),)

    assert worker._invoke_context_builder("task", events, object()) == "legacy"
    assert captured == {"task": "task", "events": events}



def test_create_application_discovers_local_context_providers_without_enable_flags(
    monkeypatch, tmp_path,
):
    from core.application import create_application

    captured = {}

    class LocalEnvironment(StubEnvironment):
        def integration_activation_allowed(self, identifier):
            return False

        def get_runtime_adapter(self, identifier):
            return None

    class FakeHindsight:
        def __init__(self, config, **kwargs):
            self.config = config
            self.kwargs = kwargs

    class FakeOpenWiki:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    monkeypatch.setattr(
        "core.application.EnvironmentManager",
        lambda **kwargs: LocalEnvironment(),
    )
    monkeypatch.setattr(
        "core.application.HindsightMemoryProvider",
        lambda config, **kwargs: captured.setdefault("hindsight", FakeHindsight(config, **kwargs)),
    )
    monkeypatch.setattr(
        "core.application.OpenWikiKnowledgeProvider",
        lambda **kwargs: captured.setdefault("openwiki", FakeOpenWiki(**kwargs)),
    )
    monkeypatch.setenv(
        "FRANKENSTEIN_HINDSIGHT_PROJECT_BANKS",
        '{"sample-project":"sample-project-bank"}',
    )
    monkeypatch.setenv(
        "FRANKENSTEIN_OPENWIKI_PACKAGE_ROOT",
        str(tmp_path / "openwiki"),
    )
    monkeypatch.delenv("FRANKENSTEIN_HINDSIGHT_ENABLED", raising=False)
    monkeypatch.delenv("FRANKENSTEIN_OPENWIKI_ENABLED", raising=False)
    monkeypatch.delenv("FRANKENSTEIN_HINDSIGHT_URL", raising=False)

    application = create_application(auto_activate_integrations=True)
    try:
        assert isinstance(application.context.memory_provider, FakeHindsight)
        assert isinstance(application.context.knowledge_provider, FakeOpenWiki)
        assert application.context.memory_provider.config.project_bank_ids == {
            "sample-project": "sample-project-bank",
        }
        assert application.context.memory_provider.kwargs[
            "discover_executable_from_path"
        ] is False
        assert application.context.memory_provider.kwargs[
            "reuse_existing_endpoint"
        ] is False
    finally:
        application.close()



def test_create_application_reuses_hindsight_only_for_explicit_url(monkeypatch):
    from core.application import create_application

    class LocalEnvironment(StubEnvironment):
        def integration_activation_allowed(self, identifier):
            return False

        def get_runtime_adapter(self, identifier):
            return None

    class FakeHindsight:
        def __init__(self, config, **kwargs):
            self.config = config
            self.kwargs = kwargs

    monkeypatch.setattr(
        "core.application.EnvironmentManager",
        lambda **kwargs: LocalEnvironment(),
    )
    monkeypatch.setattr("core.application.HindsightMemoryProvider", FakeHindsight)
    monkeypatch.setattr("core.application.shutil.which", lambda _name: None)
    monkeypatch.setenv("FRANKENSTEIN_HINDSIGHT_URL", "http://127.0.0.1:8890")
    monkeypatch.delenv("FRANKENSTEIN_HINDSIGHT_PROJECT_BANKS", raising=False)
    monkeypatch.delenv("FRANKENSTEIN_OPENWIKI_PACKAGE_ROOT", raising=False)
    monkeypatch.delenv("FRANKENSTEIN_OPENWIKI_ENABLED", raising=False)

    application = create_application(auto_activate_integrations=True)
    try:
        assert application.context.memory_provider.kwargs[
            "reuse_existing_endpoint"
        ] is True
    finally:
        application.close()


def test_create_application_configures_hindsight_without_project_bank_env_flag(
    monkeypatch,
):
    from core.application import create_application

    class LocalEnvironment(StubEnvironment):
        def integration_activation_allowed(self, identifier):
            return False

        def get_runtime_adapter(self, identifier):
            return None

    class FakeHindsight:
        def __init__(self, config, **kwargs):
            self.config = config
            self.kwargs = kwargs

    monkeypatch.setattr(
        "core.application.EnvironmentManager",
        lambda **kwargs: LocalEnvironment(),
    )
    monkeypatch.setattr(
        "core.application.HindsightMemoryProvider",
        FakeHindsight,
    )
    monkeypatch.setattr("core.application.shutil.which", lambda name: None)
    monkeypatch.delenv("FRANKENSTEIN_HINDSIGHT_PROJECT_BANKS", raising=False)
    monkeypatch.delenv("FRANKENSTEIN_HINDSIGHT_ENABLED", raising=False)
    monkeypatch.delenv("FRANKENSTEIN_OPENWIKI_PACKAGE_ROOT", raising=False)
    monkeypatch.delenv("FRANKENSTEIN_OPENWIKI_ENABLED", raising=False)
    monkeypatch.delenv("FRANKENSTEIN_HINDSIGHT_URL", raising=False)

    application = create_application(auto_activate_integrations=True)
    try:
        provider = application.context.memory_provider
        assert isinstance(provider, FakeHindsight)
        assert provider.config.bank_id_for_project("frankenstein-system") == (
            "project-frankenstein-system"
        )
        assert provider.kwargs["discover_executable_from_path"] is False
        assert provider.kwargs["reuse_existing_endpoint"] is False
    finally:
        application.close()
