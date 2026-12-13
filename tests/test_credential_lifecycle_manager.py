
import pytest
from datetime import datetime, timezone

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.authorization import (
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)
from core.credentials.leases import (
    CredentialLease,
    CredentialLeaseError,
    CredentialLeaseRegistry,
)
from core.credentials.lifecycle_manager import (
    CredentialLifecycleManager,
    CredentialLifecycleManagerError,
)
from core.credentials.providers import CredentialValue
from core.credentials.references import CredentialReference
from core.credentials.scope import CredentialProviderRegistry
from core.credentials.state import (
    CredentialIdentity,
    CredentialLifecycleStorage,
)


class Policy:
    def authorize(self, request):
        return True


def make_authorizer():
    return CredentialAuthorizer(
        user_policy=Policy(),
        project_policy=Policy(),
        task_policy=Policy(),
        harness_policy=Policy(),
    )


class MutableProvider:
    provider_id = "env"

    def __init__(self, value="old-secret", fail_set=False, fail_delete=False):
        self.value = value
        self.fail_set = fail_set
        self.fail_delete = fail_delete
        self.calls = []

    def resolve(self, reference):
        self.calls.append(("resolve", reference.id))
        if not self.value:
            raise RuntimeError("unavailable")
        return CredentialValue(self.value)

    def set(self, reference, value):
        self.calls.append(("set", reference.id))
        if self.fail_set:
            raise RuntimeError("private provider error")
        self.value = value

    def delete(self, reference):
        self.calls.append(("delete", reference.id))
        if self.fail_delete:
            raise RuntimeError("private provider error")
        self.value = None


def setup_manager(tmp_path, provider=None, clock=None):
    provider = provider or MutableProvider()
    storage = CredentialLifecycleStorage(
        tmp_path / "credentials",
        permitted_scope="user-global",
    )
    providers = CredentialProviderRegistry([provider])
    leases = CredentialLeaseRegistry()
    audit_storage = CredentialAuditStorage(
        storage.directory / "audit",
        scope=storage.permitted_scope,
        owner_id=storage.owner_id,
    )
    manager = CredentialLifecycleManager(
        storage=storage,
        authorizer=make_authorizer(),
        provider_registry=providers,
        lease_registry=leases,
        audit_storage=audit_storage,
        clock=clock,
    )
    reference = CredentialReference(
        id="openai",
        scope="user-global",
        provider="env",
        key="openai-key",
    )
    return manager, storage, provider, leases, reference


def request(reference, operation, **overrides):
    values = {
        "credential_id": reference.id,
        "execution_id": "execution-1",
        "role": "executor",
        "harness": "codex",
        "operation": operation,
        "requester_id": "user-1",
        "requester_kind": "human",
        "project_id": None,
        "task_id": None,
    }
    values.update(overrides)
    return CredentialAuthorizationRequest(**values)


def initialize(manager, reference):
    return manager.initialize(
        reference, request(reference, "initialize")
    )


def make_lease(registry, reference):
    identity = CredentialIdentity(
        scope=reference.scope,
        credential_id=reference.id,
    )
    lease = CredentialLease(
        execution_id="execution-1",
        harness_id="codex",
        credentials={reference.id: CredentialValue("old-secret")},
        allowed_credential_ids=frozenset({reference.id}),
    )
    registry.register(identity, lease, reference.id)
    return identity, lease


def test_initialize_creates_active_record(tmp_path):
    manager, storage, provider, _, reference = setup_manager(tmp_path)

    record = initialize(manager, reference)

    assert record.status == "active"
    assert record.last_operation == "created"
    assert record.revision == 1
    assert storage.get(record.identity) == record
    assert provider.calls == [("resolve", "openai")]


def test_initialize_rejects_duplicate_record(tmp_path):
    manager, _, _, _, reference = setup_manager(tmp_path)
    initialize(manager, reference)

    with pytest.raises(CredentialLifecycleManagerError):
        initialize(manager, reference)


def test_revoke_persists_state_and_invalidates_leases(tmp_path):
    manager, storage, _, registry, reference = setup_manager(tmp_path)
    initialize(manager, reference)
    identity, lease = make_lease(registry, reference)

    record = manager.revoke(
        reference, request(reference, "revoke")
    )

    assert record.status == "revoked"
    assert record.last_operation == "revoked"
    assert registry.active_lease_count(identity) == 0
    with pytest.raises(CredentialLeaseError):
        lease.get(
            reference.id,
            execution_id="execution-1",
            harness_id="codex",
        )
    assert storage.get(identity).status == "revoked"


def test_revoke_requires_existing_active_record(tmp_path):
    manager, _, _, _, reference = setup_manager(tmp_path)

    with pytest.raises(CredentialLifecycleManagerError):
        manager.revoke(reference, request(reference, "revoke"))


def test_rotation_updates_provider_and_reactivates(tmp_path):
    manager, storage, provider, registry, reference = setup_manager(
        tmp_path,
        clock=lambda: datetime(2030, 1, 2, tzinfo=timezone.utc),
    )
    initialize(manager, reference)
    identity, lease = make_lease(registry, reference)

    record = manager.rotate(
        reference,
        "new-secret",
        request(reference, "rotate"),
    )

    assert provider.value == "new-secret"
    assert record.status == "active"
    assert record.last_operation == "rotated"
    assert record.last_rotated_at == "2030-01-02T00:00:00Z"
    assert record.revision == 3
    assert storage.get(identity) == record
    assert registry.active_lease_count(identity) == 0
    with pytest.raises(CredentialLeaseError):
        lease.get(
            reference.id,
            execution_id="execution-1",
            harness_id="codex",
        )


def test_rotation_failure_leaves_credential_revoked(tmp_path):
    provider = MutableProvider(fail_set=True)
    manager, storage, _, registry, reference = setup_manager(
        tmp_path, provider
    )
    initialize(manager, reference)
    identity, lease = make_lease(registry, reference)

    with pytest.raises(CredentialLifecycleManagerError):
        manager.rotate(
            reference,
            "new-secret",
            request(reference, "rotate"),
        )

    assert storage.get(identity).status == "revoked"
    assert registry.active_lease_count(identity) == 0
    with pytest.raises(CredentialLeaseError):
        lease.get(
            reference.id,
            execution_id="execution-1",
            harness_id="codex",
        )


def test_rotation_requires_active_record(tmp_path):
    manager, _, _, _, reference = setup_manager(tmp_path)

    with pytest.raises(CredentialLifecycleManagerError):
        manager.rotate(
            reference, "new-secret", request(reference, "rotate")
        )


def test_rotation_rejects_empty_replacement(tmp_path):
    manager, _, _, _, reference = setup_manager(tmp_path)
    initialize(manager, reference)

    with pytest.raises(CredentialLifecycleManagerError):
        manager.rotate(reference, "", request(reference, "rotate"))


def test_restore_requires_provider_value(tmp_path):
    manager, storage, provider, _, reference = setup_manager(tmp_path)
    initialize(manager, reference)
    manager.revoke(reference, request(reference, "revoke"))
    provider.value = None

    with pytest.raises(CredentialLifecycleManagerError):
        manager.restore(reference, request(reference, "restore"))

    identity = CredentialIdentity("user-global", "openai")
    assert storage.get(identity).status == "revoked"


def test_restore_reactivates_available_credential(tmp_path):
    manager, storage, _, _, reference = setup_manager(tmp_path)
    initialize(manager, reference)
    manager.revoke(reference, request(reference, "revoke"))

    record = manager.restore(
        reference, request(reference, "restore")
    )

    assert record.status == "active"
    assert record.last_operation == "restored"
    assert storage.get(record.identity) == record


def test_provider_deletion_revokes_before_deleting(tmp_path):
    manager, storage, provider, registry, reference = setup_manager(tmp_path)
    initialize(manager, reference)
    identity, lease = make_lease(registry, reference)

    assert manager.delete_provider_entry(
        reference, request(reference, "delete_provider_entry")
    ) is True

    assert provider.value is None
    assert storage.get(identity).status == "revoked"
    assert registry.active_lease_count(identity) == 0
    assert provider.calls[-1] == ("delete", "openai")


def test_provider_deletion_failure_keeps_revocation(tmp_path):
    provider = MutableProvider(fail_delete=True)
    manager, storage, _, _, reference = setup_manager(tmp_path, provider)
    initialize(manager, reference)
    identity = CredentialIdentity("user-global", "openai")

    with pytest.raises(CredentialLifecycleManagerError):
        manager.delete_provider_entry(
            reference, request(reference, "delete_provider_entry")
        )

    assert storage.get(identity).status == "revoked"
    assert provider.value == "old-secret"


def test_delete_reference_state_does_not_delete_provider(tmp_path):
    manager, storage, provider, _, reference = setup_manager(tmp_path)
    initialize(manager, reference)
    manager.revoke(reference, request(reference, "revoke"))

    assert manager.delete_reference_state(
        reference, request(reference, "delete_reference_state")
    ) is True

    identity = CredentialIdentity("user-global", "openai")
    assert storage.get(identity) is None
    assert provider.value == "old-secret"


def test_reference_state_deletion_requires_revocation(tmp_path):
    manager, _, _, _, reference = setup_manager(tmp_path)
    initialize(manager, reference)

    with pytest.raises(CredentialLifecycleManagerError):
        manager.delete_reference_state(
            reference, request(reference, "delete_reference_state")
        )


def test_operation_mismatch_is_denied(tmp_path):
    manager, _, _, _, reference = setup_manager(tmp_path)

    with pytest.raises(CredentialLifecycleManagerError):
        manager.revoke(reference, request(reference, "initialize"))


def test_project_identity_must_match_storage_owner(tmp_path):
    provider = MutableProvider()
    storage = CredentialLifecycleStorage(
        tmp_path / "project",
        permitted_scope="project",
        owner_id="project-1",
    )
    audit_storage = CredentialAuditStorage(
        storage.directory / "audit",
        scope=storage.permitted_scope,
        owner_id=storage.owner_id,
    )
    manager = CredentialLifecycleManager(
        storage=storage,
        authorizer=make_authorizer(),
        provider_registry=CredentialProviderRegistry([provider]),
        lease_registry=CredentialLeaseRegistry(),
        audit_storage=audit_storage,
    )
    reference = CredentialReference(
        id="openai",
        scope="project",
        provider="env",
        key="openai-key",
    )

    with pytest.raises(CredentialLifecycleManagerError):
        manager.initialize(
            reference,
            request(reference, "initialize", project_id="project-2"),
        )

def _setup_environment_manager(tmp_path):
    from core.credentials.providers import EnvironmentCredentialProvider

    provider = EnvironmentCredentialProvider({"OPENAI_KEY": "old-secret"})
    manager, storage, _, leases, _ = setup_manager(tmp_path, provider)
    reference = CredentialReference(
        id="openai",
        scope="user-global",
        provider="env",
        key="OPENAI_KEY",
    )
    return manager, storage, provider, leases, reference


def test_environment_credential_cannot_be_rotated(tmp_path):
    manager, storage, provider, _, reference = _setup_environment_manager(tmp_path)
    initialize(manager, reference)

    with pytest.raises(CredentialLifecycleManagerError):
        manager.rotate(reference, "new-secret", request(reference, "rotate"))

    identity = CredentialIdentity("user-global", "openai")
    assert storage.get(identity).status == "active"
    assert provider.resolve(reference).reveal() == "old-secret"


def test_environment_credential_cannot_be_deleted(tmp_path):
    manager, storage, provider, _, reference = _setup_environment_manager(tmp_path)
    initialize(manager, reference)

    with pytest.raises(CredentialLifecycleManagerError):
        manager.delete_provider_entry(
            reference, request(reference, "delete_provider_entry")
        )

    identity = CredentialIdentity("user-global", "openai")
    assert storage.get(identity).status == "active"
    assert provider.resolve(reference).reveal() == "old-secret"


def test_provider_deletion_invalidates_existing_lease_access(tmp_path):
    manager, _, _, registry, reference = setup_manager(tmp_path)
    initialize(manager, reference)
    identity, lease = make_lease(registry, reference)

    manager.delete_provider_entry(
        reference,
        request(reference, "delete_provider_entry"),
    )

    assert registry.active_lease_count(identity) == 0

    with pytest.raises(CredentialLeaseError):
        lease.get(
            reference.id,
            execution_id="execution-1",
            harness_id="codex",
        )


def test_initialize_writes_authorization_then_operation_audit(tmp_path):
    manager, storage, provider, _, reference = setup_manager(tmp_path)

    manager.initialize(reference, request(reference, "initialize"))

    events = manager.audit_storage.verify()
    assert [event.event_type for event in events] == [
        "credential.authorization",
        "credential.operation_started",
        "credential.initialized",
    ]
    assert [event.outcome for event in events] == [
        "success", "started", "success",
    ]
    assert provider.calls == [("resolve", "openai")]


def test_audit_barrier_failure_prevents_initialization_mutation(
    tmp_path, monkeypatch
):
    manager, storage, provider, _, reference = setup_manager(tmp_path)

    def fail_audit(**kwargs):
        raise RuntimeError("private audit storage error")

    monkeypatch.setattr(manager.audit_storage, "append", fail_audit)

    with pytest.raises(CredentialLifecycleManagerError, match="audit write failed"):
        manager.initialize(reference, request(reference, "initialize"))

    identity = CredentialIdentity("user-global", "openai", None)
    assert storage.get(identity) is None
    assert provider.calls == []


def test_operation_started_audit_failure_prevents_initialization(
    tmp_path, monkeypatch
):
    manager, storage, provider, _, reference = setup_manager(tmp_path)
    original_append = manager.audit_storage.append
    calls = 0

    def fail_second_append(**kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("private audit storage error")
        return original_append(**kwargs)

    monkeypatch.setattr(manager.audit_storage, "append", fail_second_append)

    with pytest.raises(CredentialLifecycleManagerError, match="audit write failed"):
        manager.initialize(reference, request(reference, "initialize"))

    identity = CredentialIdentity("user-global", "openai", None)
    assert storage.get(identity) is None
    assert provider.calls == []
    events = manager.audit_storage.verify()
    assert [event.event_type for event in events] == ["credential.authorization"]

