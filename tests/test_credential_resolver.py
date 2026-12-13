import pytest
import threading
import multiprocessing
from dataclasses import replace
from datetime import datetime, timezone

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.authorization import (
    CredentialAuthorizationDecision,
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)
from core.credentials.leases import (
    CredentialLease,
    CredentialLeaseError,
    CredentialLeaseRegistry,
)
from core.credentials.lifecycle_manager import CredentialLifecycleManager
from core.credentials.state import CredentialIdentity, CredentialLifecycleStorage
from core.credentials.providers import (
    CredentialValue,
    EnvironmentCredentialProvider,
)
from core.credentials.references import (
    CredentialReference,
    CredentialReferenceRegistry,
)
from core.credentials.resolver import (
    CredentialResolutionError,
    CredentialResolver,
)
from core.credentials.scope import (
    CredentialProviderRegistry,
    CredentialScopeResolver,
)


class AllowPolicy:
    def authorize(self, request):
        return True


class DenyPolicy:
    def authorize(self, request):
        return False


def make_request(project_id="project-a"):
    return CredentialAuthorizationRequest(
        credential_id="api-key",
        execution_id="exec-1",
        role="executor",
        harness="codex",
        operation="execute",
        requester_id="orchestrator",
        requester_kind="system",
        project_id=project_id,
        task_id="task-1",
    )


def make_resolver(*, project_registry=None, policy=None, provider=None, clock=None):
    user_registry = CredentialReferenceRegistry(())
    projects = {}
    if project_registry is not None:
        projects["project-a"] = project_registry

    scope = CredentialScopeResolver(
        user_registry=user_registry,
        project_registries=projects,
    )
    authorizer = CredentialAuthorizer(
        user_policy=policy or AllowPolicy(),
        project_policy=AllowPolicy(),
        task_policy=AllowPolicy(),
        harness_policy=AllowPolicy(),
    )
    provider = provider or EnvironmentCredentialProvider(
        {"TEST_API_KEY": "test-secret"}
    )
    providers = CredentialProviderRegistry((provider,))
    if clock is None:
        return CredentialResolver(scope, authorizer, providers)
    return CredentialResolver(scope, authorizer, providers, clock=clock)


def make_project_registry():
    return CredentialReferenceRegistry((
        CredentialReference(
            id="api-key",
            scope="project",
            provider="env",
            key="TEST_API_KEY",
        ),
    ))


def test_success_returns_protected_value():
    resolver = make_resolver(project_registry=make_project_registry())
    result = resolver.resolve(
        make_request(), allowed_scopes=("project",)
    )
    assert isinstance(result, CredentialValue)
    assert result.reveal() == "test-secret"
    assert "test-secret" not in repr(result)


def test_denial_happens_before_scope_lookup(monkeypatch):
    resolver = make_resolver(
        project_registry=make_project_registry(),
        policy=DenyPolicy(),
    )

    def forbidden(*args, **kwargs):
        pytest.fail("Scope lookup occurred before authorization.")

    monkeypatch.setattr(resolver.scope_resolver, "resolve", forbidden)

    with pytest.raises(CredentialResolutionError, match="denied"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_denial_prevents_provider_access():
    class ForbiddenProvider:
        provider_id = "env"

        def resolve(self, reference):
            pytest.fail("Provider accessed after authorization denial.")

    resolver = make_resolver(
        project_registry=make_project_registry(),
        policy=DenyPolicy(),
        provider=ForbiddenProvider(),
    )
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_project_isolation():
    resolver = make_resolver(project_registry=make_project_registry())
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(
            make_request("another-project"),
            allowed_scopes=("project",),
        )


def test_disallowed_scope_is_not_used():
    resolver = make_resolver(project_registry=make_project_registry())
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(make_request(), allowed_scopes=("user-global",))


def test_missing_reference_fails_safely():
    resolver = make_resolver()
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_unknown_provider_fails_safely():
    registry = CredentialReferenceRegistry((
        CredentialReference(
            id="api-key",
            scope="project",
            provider="os_credential_store",
            key="some-key",
        ),
    ))
    resolver = make_resolver(
        project_registry=registry,
        provider=EnvironmentCredentialProvider({"TEST_API_KEY": "x"}),
    )
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(make_request(), allowed_scopes=("project",))



def test_provider_exception_is_sanitized():
    class BrokenProvider:
        provider_id = "env"

        def resolve(self, reference):
            raise RuntimeError("sensitive-provider-internal-detail")

    resolver = make_resolver(
        project_registry=make_project_registry(),
        provider=BrokenProvider(),
    )
    with pytest.raises(CredentialResolutionError) as exc:
        resolver.resolve(make_request(), allowed_scopes=("project",))
    assert "sensitive-provider-internal-detail" not in str(exc.value)


def test_invalid_provider_result_is_rejected():
    class InvalidProvider:
        provider_id = "env"

        def resolve(self, reference):
            return "raw-secret"

    resolver = make_resolver(
        project_registry=make_project_registry(),
        provider=InvalidProvider(),
    )
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_invalid_request_is_rejected():
    resolver = make_resolver(project_registry=make_project_registry())
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(object(), allowed_scopes=("project",))


def test_invalid_authorization_decision_is_rejected():
    class InvalidAuthorizer:
        def authorize(self, request):
            return object()

    resolver = make_resolver(project_registry=make_project_registry())
    object.__setattr__(resolver, "authorizer", InvalidAuthorizer())
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_authorization_exception_is_sanitized():
    class BrokenAuthorizer:
        def authorize(self, request):
            raise RuntimeError("sensitive-policy-detail")

    resolver = make_resolver(project_registry=make_project_registry())
    object.__setattr__(resolver, "authorizer", BrokenAuthorizer())
    with pytest.raises(CredentialResolutionError) as exc:
        resolver.resolve(make_request(), allowed_scopes=("project",))
    assert "sensitive-policy-detail" not in str(exc.value)


def test_scope_lookup_exception_is_sanitized(monkeypatch):
    resolver = make_resolver(project_registry=make_project_registry())

    def broken(*args, **kwargs):
        raise RuntimeError("sensitive-scope-detail")

    monkeypatch.setattr(resolver.scope_resolver, "resolve", broken)
    with pytest.raises(CredentialResolutionError) as exc:
        resolver.resolve(make_request(), allowed_scopes=("project",))
    assert "sensitive-scope-detail" not in str(exc.value)


def test_provider_is_called_only_after_authorization():
    events = []

    class RecordingPolicy:
        def authorize(self, request):
            events.append("authorized")
            return True

    class RecordingProvider:
        provider_id = "env"

        def resolve(self, reference):
            events.append("provider")
            return CredentialValue("secret")

    resolver = make_resolver(
        project_registry=make_project_registry(),
        policy=RecordingPolicy(),
        provider=RecordingProvider(),
    )
    resolver.resolve(make_request(), allowed_scopes=("project",))
    assert events == ["authorized", "provider"]


def make_expiring_project_registry(expires_at):
    return CredentialReferenceRegistry((
        CredentialReference(
            id="api-key",
            scope="project",
            provider="env",
            key="TEST_API_KEY",
            metadata={"expires_at": expires_at},
        ),
    ))


def test_future_expiration_allows_resolution():
    resolver = make_resolver(
        project_registry=make_expiring_project_registry("2030-01-01T00:00:00Z"),
        clock=lambda: datetime(2029, 1, 1, tzinfo=timezone.utc),
    )
    result = resolver.resolve(make_request(), allowed_scopes=("project",))
    assert result.reveal() == "test-secret"


def test_past_expiration_blocks_resolution():
    resolver = make_resolver(
        project_registry=make_expiring_project_registry("2020-01-01T00:00:00Z"),
        clock=lambda: datetime(2021, 1, 1, tzinfo=timezone.utc),
    )
    with pytest.raises(CredentialResolutionError, match="expired"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_exact_expiration_instant_is_expired():
    instant = datetime(2030, 1, 1, tzinfo=timezone.utc)
    resolver = make_resolver(
        project_registry=make_expiring_project_registry("2030-01-01T00:00:00Z"),
        clock=lambda: instant,
    )
    with pytest.raises(CredentialResolutionError, match="expired"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_expiration_timezone_offsets_are_compared_correctly():
    # 01:00 at UTC+01:00 is exactly midnight UTC.
    resolver = make_resolver(
        project_registry=make_expiring_project_registry("2030-01-01T01:00:00+01:00"),
        clock=lambda: datetime(2030, 1, 1, 0, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(CredentialResolutionError, match="expired"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_expired_reference_is_rejected_before_provider_access():
    class ForbiddenProvider:
        provider_id = "env"

        def resolve(self, reference):
            pytest.fail("Provider accessed for an expired credential.")

    resolver = make_resolver(
        project_registry=make_expiring_project_registry("2020-01-01T00:00:00Z"),
        provider=ForbiddenProvider(),
        clock=lambda: datetime(2021, 1, 1, tzinfo=timezone.utc),
    )
    with pytest.raises(CredentialResolutionError, match="expired"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


@pytest.mark.parametrize("expires_at", [
    "not-a-timestamp",
    "2030-01-01T00:00:00",
    "",
    123,
])
def test_invalid_expiration_fails_closed(expires_at):
    resolver = make_resolver(
        project_registry=make_expiring_project_registry(expires_at),
        clock=lambda: datetime(2029, 1, 1, tzinfo=timezone.utc),
    )
    with pytest.raises(CredentialResolutionError, match="expiration"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_invalid_clock_fails_closed_for_expiring_reference():
    resolver = make_resolver(
        project_registry=make_expiring_project_registry("2030-01-01T00:00:00Z"),
        clock=lambda: datetime(2029, 1, 1),
    )
    with pytest.raises(CredentialResolutionError, match="expiration"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_reference_without_expiration_does_not_call_clock():
    def forbidden_clock():
        pytest.fail("Clock should not be called without an expiration.")

    resolver = make_resolver(
        project_registry=make_project_registry(),
        clock=forbidden_clock,
    )
    result = resolver.resolve(make_request(), allowed_scopes=("project",))
    assert result.reveal() == "test-secret"


def make_lifecycle_storage(tmp_path, scope="project", owner_id="project-a"):
    from core.credentials.state import CredentialLifecycleStorage
    return CredentialLifecycleStorage(
        tmp_path / "credentials",
        permitted_scope=scope,
        owner_id=owner_id,
    )


def make_lifecycle_identity(scope="project", owner_id="project-a"):
    from core.credentials.state import CredentialIdentity
    return CredentialIdentity(scope, "api-key", owner_id)


def make_lifecycle_resolver(tmp_path, *, status="active", include_record=True):
    storage = make_lifecycle_storage(tmp_path)
    if include_record:
        storage.update(
            make_lifecycle_identity(),
            status="active",
            operation="created",
        )
        if status == "revoked":
            storage.update(
                make_lifecycle_identity(),
                status="revoked",
                operation="revoked",
            )

    resolver = make_resolver(project_registry=make_project_registry())
    object.__setattr__(resolver, "lifecycle_storages", {"project": storage})
    return resolver, storage


def test_lifecycle_active_record_requires_execution_lease(tmp_path):
    resolver, _ = make_lifecycle_resolver(tmp_path)

    with pytest.raises(
        CredentialResolutionError,
        match="require an execution lease",
    ):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_lifecycle_missing_record_fails_closed(tmp_path):
    resolver, _ = make_lifecycle_resolver(
        tmp_path, include_record=False
    )
    with pytest.raises(CredentialResolutionError, match="not active"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_lifecycle_revoked_record_blocks_provider_access(tmp_path):
    class ForbiddenProvider:
        provider_id = "env"

        def resolve(self, reference):
            pytest.fail("Provider accessed for revoked credential.")

    resolver, _ = make_lifecycle_resolver(tmp_path, status="revoked")
    object.__setattr__(
        resolver,
        "provider_registry",
        CredentialProviderRegistry((ForbiddenProvider(),)),
    )

    with pytest.raises(CredentialResolutionError, match="not active"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_lifecycle_project_owner_mismatch_fails_closed(tmp_path):
    resolver, _ = make_lifecycle_resolver(tmp_path)
    with pytest.raises(CredentialResolutionError):
        resolver.resolve(
            make_request("another-project"),
            allowed_scopes=("project",),
        )


def test_lifecycle_corrupt_state_fails_closed(tmp_path):
    resolver, storage = make_lifecycle_resolver(tmp_path)
    storage.path.write_text("{broken", encoding="utf-8")

    with pytest.raises(CredentialResolutionError, match="could not be validated"):
        resolver.resolve(make_request(), allowed_scopes=("project",))


def test_lifecycle_check_occurs_after_authorization(tmp_path):
    events = []

    class RecordingPolicy:
        def authorize(self, request):
            events.append("authorized")
            return True

    resolver, storage = make_lifecycle_resolver(tmp_path)
    object.__setattr__(
        resolver,
        "authorizer",
        CredentialAuthorizer(
            user_policy=RecordingPolicy(),
            project_policy=AllowPolicy(),
            task_policy=AllowPolicy(),
            harness_policy=AllowPolicy(),
        ),
    )

    original_get = storage.get

    def recording_get(identity):
        events.append("lifecycle")
        return original_get(identity)

    storage.get = recording_get
    with pytest.raises(
        CredentialResolutionError,
        match="require an execution lease",
    ):
        resolver.resolve(make_request(), allowed_scopes=("project",))
    assert events == ["authorized", "lifecycle"]

def test_concurrent_revocation_waits_for_lease_resolution(tmp_path):
    provider_entered = threading.Event()
    release_provider = threading.Event()
    revoke_started = threading.Event()
    revoke_done = threading.Event()
    errors = []

    class BlockingProvider:
        provider_id = "env"

        def resolve(self, reference):
            provider_entered.set()
            if not release_provider.wait(timeout=5):
                raise RuntimeError("Test provider timed out.")
            return CredentialValue("concurrency-test-secret")

    provider = BlockingProvider()
    registry = CredentialLeaseRegistry()
    storage = CredentialLifecycleStorage(
        tmp_path / "credentials",
        permitted_scope="project",
        owner_id="project-a",
    )
    reference = make_project_registry().get("api-key")
    identity = CredentialIdentity("project", "api-key", "project-a")

    storage.update(identity, status="active", operation="created")

    policies = {
        name: AllowPolicy()
        for name in ("user_policy", "project_policy", "task_policy", "harness_policy")
    }
    audit_storage = CredentialAuditStorage(
        storage.directory / "audit",
        scope=storage.permitted_scope,
        owner_id=storage.owner_id,
    )
    manager = CredentialLifecycleManager(
        storage=storage,
        authorizer=CredentialAuthorizer(**policies),
        provider_registry=CredentialProviderRegistry((provider,)),
        lease_registry=registry,
        audit_storage=audit_storage,
    )

    resolver = make_resolver(
        project_registry=make_project_registry(),
        provider=provider,
    )
    object.__setattr__(resolver, "lifecycle_storages", {"project": storage})
    object.__setattr__(resolver, "lease_registry", registry)

    lease = CredentialLease(
        execution_id="exec-1",
        harness_id="codex",
        credentials={},
        allowed_credential_ids=frozenset({"api-key"}),
    )

    def resolve_worker():
        try:
            resolver.resolve(
                make_request(),
                allowed_scopes=("project",),
                lease=lease,
            )
        except Exception as exc:
            errors.append(("resolve", exc))

    def revoke_worker():
        revoke_started.set()
        try:
            manager.revoke(
                reference,
                replace(
                    make_request(),
                    operation="revoke",
                    requester_id="user-1",
                    requester_kind="human",
                ),
            )
        except Exception as exc:
            errors.append(("revoke", exc))
        finally:
            revoke_done.set()

    resolver_thread = threading.Thread(target=resolve_worker)
    revoke_thread = threading.Thread(target=revoke_worker)

    try:
        resolver_thread.start()
        assert provider_entered.wait(timeout=2), "Provider was never reached."

        revoke_thread.start()
        assert revoke_started.wait(timeout=2), "Revocation did not start."

        assert not revoke_done.wait(timeout=0.2), (
            "Revocation completed while lease resolution held the shared lock."
        )
    finally:
        release_provider.set()
        resolver_thread.join(timeout=5)
        if revoke_thread.ident is not None:
            revoke_thread.join(timeout=5)

    assert not resolver_thread.is_alive()
    assert not revoke_thread.is_alive()
    assert not errors, errors
    assert revoke_done.is_set()
    assert storage.get(identity).status == "revoked"

    with pytest.raises(CredentialLeaseError):
        lease.get(
            "api-key",
            execution_id="exec-1",
            harness_id="codex",
        )

def _revision_guard_transition_worker(directory, operation):
    """Apply a lifecycle transition in an independent process."""
    from datetime import datetime, timezone
    from core.credentials.state import CredentialIdentity, CredentialLifecycleStorage

    storage = CredentialLifecycleStorage(
        directory,
        permitted_scope="project",
        owner_id="project-a",
    )
    identity = CredentialIdentity("project", "api-key", "project-a")

    with storage.transaction():
        storage.update(
            identity,
            status="revoked",
            operation="revoked",
        )
        if operation == "rotate":
            now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
            storage.update(
                identity,
                status="active",
                operation="rotated",
                rotated_at=now,
            )


def _make_revision_guarded_lease(tmp_path):
    storage = CredentialLifecycleStorage(
        tmp_path / "credentials",
        permitted_scope="project",
        owner_id="project-a",
    )
    identity = CredentialIdentity("project", "api-key", "project-a")
    storage.update(identity, status="active", operation="created")

    registry = CredentialLeaseRegistry()
    resolver = make_resolver(project_registry=make_project_registry())
    object.__setattr__(resolver, "lifecycle_storages", {"project": storage})
    object.__setattr__(resolver, "lease_registry", registry)

    lease = CredentialLease(
        execution_id="exec-1",
        harness_id="codex",
        credentials={},
        allowed_credential_ids=frozenset({"api-key"}),
    )
    resolver.resolve(
        make_request(),
        allowed_scopes=("project",),
        lease=lease,
    )
    return storage, identity, lease


@pytest.mark.parametrize("operation", ["revoke", "rotate"])
def test_lease_rejects_cross_process_lifecycle_transition(tmp_path, operation):
    storage, identity, lease = _make_revision_guarded_lease(tmp_path)

    context = multiprocessing.get_context("spawn")
    process = context.Process(
        target=_revision_guard_transition_worker,
        args=(str(storage.directory), operation),
    )
    process.start()
    process.join(timeout=15)

    if process.is_alive():
        process.terminate()
        process.join(timeout=5)
        pytest.fail("Lifecycle transition worker timed out.")

    assert process.exitcode == 0
    record = storage.get(identity)
    assert record is not None

    if operation == "revoke":
        assert record.status == "revoked"
    else:
        assert record.status == "active"
        assert record.last_operation == "rotated"

    with pytest.raises(CredentialLeaseError, match="lifecycle state changed"):
        lease.get(
            "api-key",
            execution_id="exec-1",
            harness_id="codex",
        )

    assert lease.invalidate("api-key") is False


def test_lease_fails_closed_when_lifecycle_record_disappears(tmp_path):
    storage, identity, lease = _make_revision_guarded_lease(tmp_path)
    assert storage.delete_reference_state(identity)

    with pytest.raises(CredentialLeaseError, match="lifecycle state changed"):
        lease.get(
            "api-key",
            execution_id="exec-1",
            harness_id="codex",
        )


def test_lease_fails_closed_when_lifecycle_state_is_corrupt(tmp_path):
    storage, _, lease = _make_revision_guarded_lease(tmp_path)
    storage.path.write_text("{broken", encoding="utf-8")

    with pytest.raises(CredentialLeaseError, match="lifecycle state changed"):
        lease.get(
            "api-key",
            execution_id="exec-1",
            harness_id="codex",
        )

def test_transient_provider_error_retries_then_succeeds():
    from core.credentials.providers import (
        CredentialValue,
        TransientCredentialProviderError,
    )

    class FlakyProvider:
        provider_id = "env"

        def __init__(self):
            self.calls = 0

        def resolve(self, reference):
            self.calls += 1
            if self.calls < 3:
                raise TransientCredentialProviderError("temporary")
            return CredentialValue("retry-secret")

    provider = FlakyProvider()
    delays = []
    base = make_resolver(
        project_registry=make_project_registry(),
        provider=provider,
    )
    resolver = CredentialResolver(
        base.scope_resolver,
        base.authorizer,
        base.provider_registry,
        retry_attempts=3,
        retry_backoff_seconds=0.2,
        retry_sleep=delays.append,
    )

    result = resolver.resolve(make_request(), allowed_scopes=("project",))

    assert result.reveal() == "retry-secret"
    assert provider.calls == 3
    assert delays == [0.2, 0.4]


def test_transient_provider_error_stops_at_retry_limit():
    from core.credentials.providers import TransientCredentialProviderError

    class FlakyProvider:
        provider_id = "env"

        def __init__(self):
            self.calls = 0

        def resolve(self, reference):
            self.calls += 1
            raise TransientCredentialProviderError("temporary")

    provider = FlakyProvider()
    delays = []
    base = make_resolver(
        project_registry=make_project_registry(),
        provider=provider,
    )
    resolver = CredentialResolver(
        base.scope_resolver,
        base.authorizer,
        base.provider_registry,
        retry_attempts=3,
        retry_sleep=delays.append,
    )

    with pytest.raises(CredentialResolutionError, match="transient retries"):
        resolver.resolve(make_request(), allowed_scopes=("project",))

    assert provider.calls == 3
    assert delays == [0.05, 0.1]


def test_generic_provider_error_is_never_retried():
    class BrokenProvider:
        provider_id = "env"

        def __init__(self):
            self.calls = 0

        def resolve(self, reference):
            self.calls += 1
            raise RuntimeError("provider failure")

    provider = BrokenProvider()
    delays = []
    base = make_resolver(
        project_registry=make_project_registry(),
        provider=provider,
    )
    resolver = CredentialResolver(
        base.scope_resolver,
        base.authorizer,
        base.provider_registry,
        retry_attempts=5,
        retry_sleep=delays.append,
    )

    with pytest.raises(CredentialResolutionError):
        resolver.resolve(make_request(), allowed_scopes=("project",))

    assert provider.calls == 1
    assert delays == []


def test_retry_configuration_rejects_invalid_attempt_limits():
    from dataclasses import replace

    base = make_resolver(project_registry=make_project_registry())

    for invalid in (0, -1, 6, True, 1.5):
        with pytest.raises(CredentialResolutionError):
            replace(base, retry_attempts=invalid)


def test_retry_configuration_rejects_invalid_backoff():
    from dataclasses import replace

    base = make_resolver(project_registry=make_project_registry())

    for invalid in (-0.1, 2.1, float("inf"), float("nan"), True):
        with pytest.raises(CredentialResolutionError):
            replace(base, retry_backoff_seconds=invalid)
