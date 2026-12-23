"""Trusted composition tests for the fixed GitHub metadata broker."""

from core.credentials.broker_github import (
    GitHubRepositoryMetadataOperation,
    create_github_repository_metadata_invocation_service,
    create_github_repository_metadata_invocation_service_factory,
    BrokerOperationError,
    GitHubRepositoryRegistration,
)
from pathlib import Path

from core.credentials.resolver import CredentialResolver
from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.authorization import CredentialAuthorizer
from core.credentials.leases import CredentialLeaseRegistry
from core.credentials.providers import EnvironmentCredentialProvider
from core.credentials.references import CredentialReference, CredentialReferenceRegistry
from core.credentials.scope import CredentialProviderRegistry, CredentialScopeResolver
from core.credentials.state import CredentialLifecycleStorage


class _Repository:
    def get_broker_execution_snapshot(self, task_id, attempt_id):
        raise AssertionError("Snapshot lookup is deferred until invocation.")


def test_github_metadata_service_registers_only_the_fixed_operation():
    # The service factory must not reconstruct or widen the operation. Its
    # already-validated handler is the sole immutable registration.
    operation = _project_operation()
    service = create_github_repository_metadata_invocation_service(
        repository=_Repository(),
        operation=operation,
        requester_id="frankenstein-worker",
    )

    assert service._dispatcher._registry.operation_ids == (
        "github.repository.read_metadata.v1",
    )
    assert service._dispatcher._registry.resolve(
        "github.repository.read_metadata.v1"
    ) is operation
    assert service._context_factory._requester_id == "frankenstein-worker"


def test_github_metadata_service_rejects_untrusted_handler_type():
    try:
        create_github_repository_metadata_invocation_service(
            repository=_Repository(),
            operation=object(),
            requester_id="frankenstein-worker",
        )
    except TypeError as exc:
        assert "trusted GitHub repository metadata operation" in str(exc)
    else:
        raise AssertionError("Untrusted operation type was accepted.")



def test_task_scoped_factory_resolves_and_composes_only_trusted_operation():
    operation = _project_operation()
    selectors = []

    def resolve(task_id, attempt_id):
        selectors.append((task_id, attempt_id))
        return operation

    factory = create_github_repository_metadata_invocation_service_factory(
        repository=_Repository(),
        operation_resolver=resolve,
        requester_id="frankenstein-worker",
    )
    service = factory("task-1", "attempt-1")

    assert selectors == [("task-1", "attempt-1")]
    assert service._dispatcher._registry.resolve(
        "github.repository.read_metadata.v1"
    ) is operation


def test_task_scoped_factory_fails_closed_when_registration_is_missing():
    factory = create_github_repository_metadata_invocation_service_factory(
        repository=_Repository(),
        operation_resolver=lambda _task_id, _attempt_id: None,
        requester_id="frankenstein-worker",
    )
    try:
        factory("task-1", "attempt-1")
    except BrokerOperationError as exc:
        assert str(exc) == "operation_not_registered"
    else:
        raise AssertionError("Missing project operation was accepted.")



def _active_snapshot(project_id="project-1"):
    from types import SimpleNamespace
    from core.orchestrator.models import AttemptStatus, TaskStatus

    task = SimpleNamespace(
        id="task-1", status=TaskStatus.EXECUTING,
        current_attempt_id="attempt-1",
        request=SimpleNamespace(project_id=project_id),
    )
    attempt = SimpleNamespace(
        id="attempt-1", task_id="task-1", status=AttemptStatus.RUNNING,
        metadata={"dispatch_state": "started"},
    )
    return task, attempt


class _ProjectRepository:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot or _active_snapshot()
        self.calls = []

    def get_broker_execution_snapshot(self, task_id, attempt_id):
        self.calls.append((task_id, attempt_id))
        return self.snapshot


def _project_operation(project_id="project-1"):
    operation = object.__new__(GitHubRepositoryMetadataOperation)
    operation.registration = GitHubRepositoryRegistration(
        project_id=project_id,
        owner="example-owner",
        repository="example-repo",
        credential_id="github-read",
    )
    class _Allow:
        def authorize(self, _request):
            return True

    reference = CredentialReference(
        id="github-read",
        scope="project",
        provider="env",
        key="GITHUB_READ_TOKEN",
    )
    project_registry = CredentialReferenceRegistry((reference,))
    scope_resolver = CredentialScopeResolver(
        user_registry=CredentialReferenceRegistry(()),
        project_registries={project_id: project_registry},
    )
    resolver = CredentialResolver(
        scope_resolver=scope_resolver,
        authorizer=CredentialAuthorizer(
            user_policy=_Allow(),
            project_policy=_Allow(),
            task_policy=_Allow(),
            harness_policy=_Allow(),
        ),
        provider_registry=CredentialProviderRegistry((
            EnvironmentCredentialProvider({"GITHUB_READ_TOKEN": "test-secret"}),
        )),
        lifecycle_storages={
            "project": CredentialLifecycleStorage(
                Path("unused-test-lifecycle"),
                permitted_scope="project",
                owner_id=project_id,
            ),
        },
        lease_registry=CredentialLeaseRegistry(),
    )
    operation.resolver = resolver
    operation.audit_storage = CredentialAuditStorage(
        Path("unused-test-audit"),
        scope="project",
        owner_id=project_id,
    )
    return operation


def test_project_bound_factory_selects_only_persisted_project_registration():
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    operation = _project_operation()
    repository = _ProjectRepository()
    factory = create_project_bound_github_repository_metadata_invocation_service_factory(
        repository=repository,
        operations_by_project={"project-1": operation},
        requester_id="frankenstein-worker",
    )

    service = factory("task-1", "attempt-1")

    assert repository.calls == [("task-1", "attempt-1")]
    assert service._dispatcher._registry.resolve(
        "github.repository.read_metadata.v1"
    ) is operation


def test_project_bound_factory_rejects_unregistered_persisted_project():
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    operation = _project_operation()
    repository = _ProjectRepository(_active_snapshot("project-2"))
    factory = create_project_bound_github_repository_metadata_invocation_service_factory(
        repository=repository,
        operations_by_project={"project-1": operation},
        requester_id="frankenstein-worker",
    )

    try:
        factory("task-1", "attempt-1")
    except BrokerOperationError as exc:
        assert str(exc) == "project_operation_not_registered"
    else:
        raise AssertionError("Unregistered project operation was accepted.")


def test_project_bound_factory_rejects_noncurrent_attempt_before_composition():
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    operation = _project_operation()
    task, attempt = _active_snapshot()
    task.current_attempt_id = "attempt-2"
    repository = _ProjectRepository((task, attempt))
    factory = create_project_bound_github_repository_metadata_invocation_service_factory(
        repository=repository,
        operations_by_project={"project-1": operation},
        requester_id="frankenstein-worker",
    )

    try:
        factory("task-1", "attempt-1")
    except BrokerOperationError as exc:
        assert str(exc) == "attempt_not_current"
    else:
        raise AssertionError("Stale attempt operation was composed.")



def test_project_bound_factory_rejects_dispatch_not_confirmed():
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    operation = _project_operation()
    task, attempt = _active_snapshot()
    attempt.metadata = {"dispatch_state": "prepared"}
    factory = create_project_bound_github_repository_metadata_invocation_service_factory(
        repository=_ProjectRepository((task, attempt)),
        operations_by_project={"project-1": operation},
        requester_id="frankenstein-worker",
    )

    try:
        factory("task-1", "attempt-1")
    except BrokerOperationError as exc:
        assert str(exc) == "dispatch_not_confirmed"
    else:
        raise AssertionError("Unstarted dispatch was accepted.")


def test_project_bound_factory_freezes_operation_allowlist_at_composition():
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    first = _project_operation("project-1")
    second = _project_operation("project-2")
    configured = {"project-1": first}
    factory = create_project_bound_github_repository_metadata_invocation_service_factory(
        repository=_ProjectRepository(_active_snapshot("project-2")),
        operations_by_project=configured,
        requester_id="frankenstein-worker",
    )
    configured["project-2"] = second

    try:
        factory("task-1", "attempt-1")
    except BrokerOperationError as exc:
        assert str(exc) == "project_operation_not_registered"
    else:
        raise AssertionError("Post-composition mapping mutation widened the allowlist.")


def test_project_bound_factory_converts_repository_failure_to_safe_error():
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    class _UnavailableRepository:
        def get_broker_execution_snapshot(self, _task_id, _attempt_id):
            raise RuntimeError("sensitive database detail")

    factory = create_project_bound_github_repository_metadata_invocation_service_factory(
        repository=_UnavailableRepository(),
        operations_by_project={"project-1": _project_operation()},
        requester_id="frankenstein-worker",
    )
    try:
        factory("task-1", "attempt-1")
    except BrokerOperationError as exc:
        assert str(exc) == "execution_state_unavailable"
        assert "sensitive" not in str(exc)
    else:
        raise AssertionError("Unavailable task state was accepted.")



def test_github_metadata_service_rejects_uninitialized_operation_instance():
    operation = object.__new__(GitHubRepositoryMetadataOperation)
    try:
        create_github_repository_metadata_invocation_service(
            repository=_Repository(),
            operation=operation,
            requester_id="frankenstein-worker",
        )
    except TypeError as exc:
        assert "fully initialized project-bound" in str(exc)
    else:
        raise AssertionError("Uninitialized operation instance was accepted.")


def test_project_bound_factory_rejects_uninitialized_operation_at_composition():
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    operation = object.__new__(GitHubRepositoryMetadataOperation)
    try:
        create_project_bound_github_repository_metadata_invocation_service_factory(
            repository=_ProjectRepository(),
            operations_by_project={"project-1": operation},
            requester_id="frankenstein-worker",
        )
    except ValueError as exc:
        assert "invalid binding" in str(exc)
    else:
        raise AssertionError("Uninitialized project operation was accepted.")



def test_github_metadata_service_rejects_missing_authorization_layer():
    from dataclasses import replace
    from core.credentials.authorization import CredentialAuthorizer

    operation = _project_operation()
    operation.resolver = replace(
        operation.resolver,
        authorizer=CredentialAuthorizer(
            user_policy=type("Allow", (), {"authorize": lambda self, _request: True})(),
            project_policy=type("Allow", (), {"authorize": lambda self, _request: True})(),
            task_policy=None,
            harness_policy=type("Allow", (), {"authorize": lambda self, _request: True})(),
        ),
    )
    try:
        create_github_repository_metadata_invocation_service(
            repository=_Repository(),
            operation=operation,
            requester_id="frankenstein-worker",
        )
    except TypeError as exc:
        assert "fully authorized" in str(exc)
    else:
        raise AssertionError("Operation with a missing authorization layer was accepted.")


def test_project_bound_factory_rejects_wrong_project_lifecycle_owner():
    from dataclasses import replace
    from pathlib import Path
    from core.credentials.state import CredentialLifecycleStorage
    from core.credentials.broker_github import (
        create_project_bound_github_repository_metadata_invocation_service_factory,
    )

    operation = _project_operation()
    operation.resolver = replace(
        operation.resolver,
        lifecycle_storages={
            "project": CredentialLifecycleStorage(
                Path("unused-wrong-owner"),
                permitted_scope="project",
                owner_id="project-2",
            ),
        },
    )
    try:
        create_project_bound_github_repository_metadata_invocation_service_factory(
            repository=_ProjectRepository(),
            operations_by_project={"project-1": operation},
            requester_id="frankenstein-worker",
        )
    except ValueError as exc:
        assert "invalid binding" in str(exc)
    else:
        raise AssertionError("Cross-project lifecycle storage was accepted.")
