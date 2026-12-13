import pytest

from core.credentials.delivery import CredentialDeliveryError
from core.credentials.leases import CredentialLease, CredentialLeaseError
from core.credentials.providers import CredentialValue


def make_lease(**overrides):
    values = {
        "execution_id": "exec-001",
        "harness_id": "codex",
        "credentials": {"openai": CredentialValue("secret-value")},
        "allowed_credential_ids": frozenset({"openai"}),
    }
    values.update(overrides)
    return CredentialLease(**values)


def test_lease_returns_value_for_matching_execution_and_harness():
    lease = make_lease()
    value = lease.get(
        "openai", execution_id="exec-001", harness_id="codex"
    )
    assert isinstance(value, CredentialValue)
    assert value.reveal() == "secret-value"


def test_execution_mismatch_rejected():
    lease = make_lease()
    with pytest.raises(CredentialLeaseError):
        lease.get("openai", execution_id="exec-002", harness_id="codex")


def test_harness_mismatch_rejected():
    lease = make_lease()
    with pytest.raises(CredentialLeaseError):
        lease.get("openai", execution_id="exec-001", harness_id="other")


def test_credential_outside_allowlist_rejected():
    lease = make_lease()
    with pytest.raises(CredentialLeaseError):
        lease.get("other", execution_id="exec-001", harness_id="codex")


def test_allowed_but_unavailable_credential_rejected():
    lease = make_lease(
        credentials={},
        allowed_credential_ids=frozenset({"openai"}),
    )
    with pytest.raises(CredentialLeaseError):
        lease.get("openai", execution_id="exec-001", harness_id="codex")


def test_close_is_idempotent_and_blocks_access():
    lease = make_lease()
    lease.close()
    lease.close()
    assert lease.closed
    with pytest.raises(CredentialLeaseError):
        lease.get("openai", execution_id="exec-001", harness_id="codex")


def test_context_manager_closes_lease():
    lease = make_lease()
    with lease as active:
        assert active is lease
        assert not active.closed
    assert lease.closed


def test_exception_inside_context_still_closes_lease():
    lease = make_lease()
    with pytest.raises(RuntimeError):
        with lease:
            raise RuntimeError("test")
    assert lease.closed


def test_closed_lease_cannot_be_reentered():
    lease = make_lease()
    lease.close()
    with pytest.raises(CredentialLeaseError):
        with lease:
            pass


def test_credentials_outside_allowlist_rejected_at_construction():
    with pytest.raises(CredentialLeaseError):
        make_lease(
            credentials={
                "openai": CredentialValue("secret"),
                "other": CredentialValue("secret2"),
            }
        )


def test_non_credential_value_rejected():
    with pytest.raises(CredentialLeaseError):
        make_lease(credentials={"openai": "secret-value"})


def test_duplicate_allowlist_rejected():
    with pytest.raises(CredentialLeaseError):
        make_lease(allowed_credential_ids=("openai", "openai"))


def test_string_allowlist_rejected():
    with pytest.raises(CredentialLeaseError):
        make_lease(allowed_credential_ids="openai")


def test_representation_does_not_expose_secret():
    lease = make_lease()
    assert "secret-value" not in repr(lease)
    assert "secret-value" not in str(lease)
    assert "[REDACTED]" in repr(lease)


def test_metadata_is_available_without_exposing_values():
    lease = make_lease()
    assert lease.execution_id == "exec-001"
    assert lease.harness_id == "codex"
    assert lease.allowed_credential_ids == frozenset({"openai"})
    assert "secret-value" not in repr(lease.allowed_credential_ids)


def test_lease_invalidate_removes_only_selected_credential():
    lease = make_lease(
        credentials={
            "openai": CredentialValue("first"),
            "anthropic": CredentialValue("second"),
        },
        allowed_credential_ids=frozenset({"openai", "anthropic"}),
    )
    assert lease.invalidate("openai")
    with pytest.raises(CredentialLeaseError):
        lease.get("openai", execution_id="exec-001", harness_id="codex")
    assert lease.get(
        "anthropic", execution_id="exec-001", harness_id="codex"
    ).reveal() == "second"


def test_registry_invalidates_all_matching_leases():
    from core.credentials.leases import CredentialLeaseRegistry
    from core.credentials.state import CredentialIdentity

    identity = CredentialIdentity("user-global", "openai")
    registry = CredentialLeaseRegistry()
    first = make_lease()
    second = make_lease(execution_id="exec-002")
    registry.register(identity, first, "openai")
    registry.register(identity, second, "openai")

    assert registry.active_lease_count(identity) == 2
    assert registry.invalidate(identity) == 2
    assert registry.active_lease_count(identity) == 0

    for lease in (first, second):
        with pytest.raises(CredentialLeaseError):
            lease.get("openai", execution_id=lease.execution_id, harness_id="codex")


def test_registry_keeps_project_scopes_isolated():
    from core.credentials.leases import CredentialLeaseRegistry
    from core.credentials.state import CredentialIdentity

    registry = CredentialLeaseRegistry()
    identity_a = CredentialIdentity("project", "openai", "project-a")
    identity_b = CredentialIdentity("project", "openai", "project-b")
    first = make_lease()
    second = make_lease(execution_id="exec-002")

    registry.register(identity_a, first, "openai")
    registry.register(identity_b, second, "openai")

    assert registry.invalidate(identity_a) == 1
    with pytest.raises(CredentialLeaseError):
        first.get("openai", execution_id="exec-001", harness_id="codex")
    assert second.get(
        "openai", execution_id="exec-002", harness_id="codex"
    ).reveal() == "secret-value"


def test_closing_lease_unregisters_it():
    from core.credentials.leases import CredentialLeaseRegistry
    from core.credentials.state import CredentialIdentity

    identity = CredentialIdentity("user-global", "openai")
    registry = CredentialLeaseRegistry()
    lease = make_lease()
    registry.register(identity, lease, "openai")
    assert registry.active_lease_count(identity) == 1

    lease.close()
    assert registry.active_lease_count(identity) == 0
    assert registry.invalidate(identity) == 0


def test_registry_rejects_mismatched_identity():
    from core.credentials.leases import CredentialLeaseRegistry
    from core.credentials.state import CredentialIdentity

    registry = CredentialLeaseRegistry()
    lease = make_lease()
    identity = CredentialIdentity("user-global", "different-id")

    with pytest.raises(CredentialLeaseError):
        registry.register(identity, lease, "openai")


def test_prepared_delivery_fails_after_individual_invalidation():
    from core.credentials.preparation import prepare_credential_delivery
    from core.credentials.delivery import (
        CredentialDeliveryError,
        HarnessCredentialCapabilities,
    )

    active = make_lease()
    prepared = prepare_credential_delivery(
        lease=active,
        capabilities=HarnessCredentialCapabilities(
            harness_id="codex",
            supported_methods=frozenset({"stdin"}),
            environment_allowlist=frozenset(),
            subprocess_environment_control=True,
            prevents_model_context_exposure=True,
            execution_isolation=True,
        ),
        method="stdin",
        credential_ids=("openai",),
    )
    assert active.invalidate("openai")
    with pytest.raises(CredentialDeliveryError):
        prepared.get_credential("openai")


def test_store_adds_authorized_credential_to_lease():
    lease = make_lease(credentials={})
    lease.store(
        "openai",
        CredentialValue("new-secret"),
        execution_id="exec-001",
        harness_id="codex",
    )
    assert lease.get(
        "openai", execution_id="exec-001", harness_id="codex"
    ).reveal() == "new-secret"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"execution_id": "wrong", "harness_id": "codex"},
        {"execution_id": "exec-001", "harness_id": "wrong"},
    ],
)
def test_store_rejects_wrong_execution_or_harness(kwargs):
    lease = make_lease(credentials={})
    with pytest.raises(CredentialLeaseError):
        lease.store(
            "openai",
            CredentialValue("secret"),
            **kwargs,
        )


def test_store_rejects_credential_outside_allowlist():
    lease = make_lease(
        credentials={},
        allowed_credential_ids=frozenset({"anthropic"}),
    )
    with pytest.raises(CredentialLeaseError):
        lease.store(
            "openai",
            CredentialValue("secret"),
            execution_id="exec-001",
            harness_id="codex",
        )


def test_store_rejects_duplicate_credential():
    lease = make_lease()
    with pytest.raises(CredentialLeaseError):
        lease.store(
            "openai",
            CredentialValue("replacement"),
            execution_id="exec-001",
            harness_id="codex",
        )


def test_store_rejects_invalid_value():
    lease = make_lease(credentials={})
    with pytest.raises(CredentialLeaseError):
        lease.store(
            "openai",
            "plaintext",
            execution_id="exec-001",
            harness_id="codex",
        )


def test_store_rejects_closed_lease():
    lease = make_lease(credentials={})
    lease.close()
    with pytest.raises(CredentialLeaseError):
        lease.store(
            "openai",
            CredentialValue("secret"),
            execution_id="exec-001",
            harness_id="codex",
        )


def test_registry_synchronized_context_is_reentrant():
    from core.credentials.leases import CredentialLeaseRegistry

    registry = CredentialLeaseRegistry()
    with registry.synchronized():
        with registry.synchronized():
            assert registry.active_lease_count(
                __import__(
                    "core.credentials.state",
                    fromlist=["CredentialIdentity"],
                ).CredentialIdentity("user-global", "openai")
            ) == 0
