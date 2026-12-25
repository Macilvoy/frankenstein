from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from core.policies.authorization import AuthenticatedPrincipal
from core.projects.authorization import (
    ProjectAccessDeniedError,
    ProjectAuthorizationError,
    ProjectAuthorizationResolver,
    ProjectContextUnavailableError,
)
from core.projects.location_registry import ProjectLocationRegistry
from core.projects.location_storage import ProjectLocationStorage


class PrincipalProvider:
    def __init__(self, principal):
        self.principal = principal

    def resolve_current_principal(self):
        return self.principal


class AccessPolicy:
    def __init__(self, allowed=True):
        self.allowed = allowed
        self.calls = []

    def is_project_allowed(self, principal, project_id):
        self.calls.append((principal.subject, project_id))
        return self.allowed


def make_principal(now=None, **overrides):
    now = now or datetime.now(timezone.utc)
    values = {
        "issuer": "https://identity.example.test",
        "subject": "user:alice",
        "provider_id": "test-oidc",
        "authenticated_at": now - timedelta(seconds=10),
        "expires_at": now + timedelta(minutes=10),
        "authentication_method": "pwd",
        "assurance_level": "aal2",
    }
    values.update(overrides)
    return AuthenticatedPrincipal(**values)


def make_project(path, project_id="test-project"):
    path.mkdir(parents=True)
    metadata = path / ".frankenstein"
    metadata.mkdir()
    (metadata / "project.yaml").write_text(
        f"schema_version: 1\nid: {project_id}\nname: Test\nproject_type: generic\n",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def setup(tmp_path):
    registry = ProjectLocationRegistry(
        storage=ProjectLocationStorage(tmp_path / "registry")
    )
    checkout = make_project(tmp_path / "checkout")
    location = registry.register(checkout)
    now = datetime.now(timezone.utc)
    principal = make_principal(now)
    policy = AccessPolicy()
    resolver = ProjectAuthorizationResolver(
        registry=registry,
        principal_provider=PrincipalProvider(principal),
        access_policy=policy,
        clock=lambda: now,
    )
    return registry, checkout, location, principal, policy, resolver, now


def test_resolves_active_checkout_from_registry_not_request_path(setup):
    registry, checkout, location, principal, policy, resolver, _ = setup

    context = resolver.resolve("test-project")

    assert context.principal is principal
    assert context.snapshot.project_id == "test-project"
    assert context.snapshot.location_id == location.location_id
    assert context.snapshot.canonical_path == checkout.resolve()
    assert policy.calls == [(principal.subject, "test-project")]


def test_explicit_checkout_must_belong_to_selected_project(setup):
    registry, _, _, _, policy, resolver, _ = setup

    with pytest.raises(ProjectContextUnavailableError):
        resolver.resolve("test-project", uuid4())

    assert policy.calls == []


def test_unknown_project_fails_before_policy_lookup(setup):
    _, _, _, _, policy, resolver, _ = setup

    with pytest.raises(ProjectContextUnavailableError):
        resolver.resolve("unknown-project")

    assert policy.calls == []


def test_policy_denial_fails_closed(setup):
    registry, _, _, _, _, _, now = setup
    policy = AccessPolicy(allowed=False)
    resolver = ProjectAuthorizationResolver(
        registry=registry,
        principal_provider=PrincipalProvider(make_principal(now)),
        access_policy=policy,
        clock=lambda: now,
    )

    with pytest.raises(ProjectAccessDeniedError):
        resolver.resolve("test-project")


def test_policy_must_return_literal_true(setup):
    registry, _, _, _, _, _, now = setup
    policy = AccessPolicy(allowed=1)
    resolver = ProjectAuthorizationResolver(
        registry=registry,
        principal_provider=PrincipalProvider(make_principal(now)),
        access_policy=policy,
        clock=lambda: now,
    )

    with pytest.raises(ProjectAccessDeniedError):
        resolver.resolve("test-project")


def test_changed_manifest_fails_before_policy_lookup(setup):
    registry, checkout, _, _, policy, resolver, _ = setup
    (checkout / ".frankenstein" / "project.yaml").write_text(
        "schema_version: 1\nid: test-project\nname: Tampered\nproject_type: generic\n",
        encoding="utf-8",
    )

    with pytest.raises(ProjectContextUnavailableError):
        resolver.resolve("test-project")

    assert policy.calls == []


def test_stale_and_expired_principals_fail_closed(setup):
    registry, _, _, _, _, _, now = setup
    stale = make_principal(now, authenticated_at=now - timedelta(hours=1))
    expired = make_principal(now, expires_at=now - timedelta(seconds=1))

    for principal in (stale, expired):
        resolver = ProjectAuthorizationResolver(
            registry=registry,
            principal_provider=PrincipalProvider(principal),
            access_policy=AccessPolicy(),
            clock=lambda: now,
        )
        with pytest.raises(ProjectAuthorizationError):
            resolver.resolve("test-project")


def test_policy_exception_fails_closed(setup):
    registry, _, _, _, _, _, now = setup

    class BrokenPolicy:
        def is_project_allowed(self, principal, project_id):
            raise RuntimeError("internal policy detail")

    resolver = ProjectAuthorizationResolver(
        registry=registry,
        principal_provider=PrincipalProvider(make_principal(now)),
        access_policy=BrokenPolicy(),
        clock=lambda: now,
    )
    with pytest.raises(ProjectAuthorizationError, match="Project access policy failed"):
        resolver.resolve("test-project")


def test_task_request_selectors_are_authorized_against_registry(setup):
    from core.orchestrator.models import TaskRequest

    _, _, location, _, _, resolver, _ = setup
    request = TaskRequest(
        request="Inspect this project",
        project_id="test-project",
        checkout_id=str(location.location_id),
    )
    assert resolver.authorize_request(request).snapshot.location_id == location.location_id

    forged = TaskRequest(
        request="Inspect another checkout",
        project_id="test-project",
        checkout_id=str(uuid4()),
    )
    with pytest.raises(ProjectContextUnavailableError):
        resolver.authorize_request(forged)


def test_missing_or_invalid_project_selector_fails_closed(setup):
    _, _, _, _, _, resolver, _ = setup

    with pytest.raises(ProjectContextUnavailableError):
        resolver.resolve(None)

    with pytest.raises(ProjectContextUnavailableError):
        resolver.resolve("  ")


def test_registered_checkout_from_another_project_is_rejected(setup, tmp_path):
    registry, _, _, _, policy, resolver, _ = setup
    other_checkout = make_project(tmp_path / "other", "other-project")
    other_location = registry.register(other_checkout)

    with pytest.raises(ProjectContextUnavailableError):
        resolver.resolve("test-project", other_location.location_id)

    assert policy.calls == []

def test_concurrent_project_authorization_keeps_policy_decisions_scoped(
    setup, tmp_path
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    registry, _, _, principal, _, _, now = setup
    other_checkout = make_project(tmp_path / "other-concurrent", "other-project")
    registry.register(other_checkout)
    rendezvous = Barrier(2)

    class ProjectScopedConcurrentPolicy:
        def __init__(self):
            self.calls = []

        def is_project_allowed(self, current_principal, project_id):
            assert current_principal is principal
            self.calls.append(project_id)
            rendezvous.wait(timeout=5)
            return project_id == "test-project"

    policy = ProjectScopedConcurrentPolicy()
    resolver = ProjectAuthorizationResolver(
        registry=registry,
        principal_provider=PrincipalProvider(principal),
        access_policy=policy,
        clock=lambda: now,
    )

    def resolve(project_id):
        return resolver.resolve(project_id)

    with ThreadPoolExecutor(max_workers=2) as pool:
        allowed_future = pool.submit(resolve, "test-project")
        denied_future = pool.submit(resolve, "other-project")
        allowed_context = allowed_future.result(timeout=10)
        with pytest.raises(ProjectAccessDeniedError):
            denied_future.result(timeout=10)

    assert allowed_context.snapshot.project_id == "test-project"
    assert sorted(policy.calls) == ["other-project", "test-project"]

