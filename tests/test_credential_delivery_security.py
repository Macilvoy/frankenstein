import pytest

from core.credentials.delivery import (
    CredentialDeliveryError,
    HarnessCredentialCapabilities,
)
from core.credentials.leases import CredentialLease, CredentialLeaseError
from core.credentials.preparation import prepare_credential_delivery
from core.credentials.providers import CredentialValue


def capabilities():
    return HarnessCredentialCapabilities(
        harness_id="codex",
        supported_methods=frozenset({"stdin", "environment"}),
        environment_allowlist=frozenset({"OPENAI_API_KEY"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )


def lease(execution_id="exec-001", harness_id="codex"):
    return CredentialLease(
        execution_id=execution_id,
        harness_id=harness_id,
        credentials={"openai": CredentialValue("sensitive-test-value")},
        allowed_credential_ids=frozenset({"openai"}),
    )


def test_public_package_exports_are_available():
    from core.credentials import (
        CredentialDeliveryError as ExportedDeliveryError,
        CredentialLease as ExportedLease,
        CredentialLeaseError as ExportedLeaseError,
        HarnessCredentialCapabilities as ExportedCapabilities,
        PreparedCredentialDelivery,
        prepare_credential_delivery as exported_prepare,
    )

    assert ExportedDeliveryError is CredentialDeliveryError
    assert ExportedLease is CredentialLease
    assert ExportedLeaseError is CredentialLeaseError
    assert ExportedCapabilities is HarnessCredentialCapabilities
    assert callable(exported_prepare)
    assert PreparedCredentialDelivery is not None


def test_two_executions_cannot_access_each_others_leases():
    first = lease("exec-001")
    second = lease("exec-002")

    with pytest.raises(CredentialLeaseError):
        first.get(
            "openai", execution_id="exec-002", harness_id="codex"
        )

    with pytest.raises(CredentialLeaseError):
        second.get(
            "openai", execution_id="exec-001", harness_id="codex"
        )


def test_prepared_delivery_is_bound_to_its_execution():
    prepared = prepare_credential_delivery(
        lease=lease("exec-001"),
        capabilities=capabilities(),
        method="stdin",
        credential_ids=("openai",),
    )

    assert prepared.execution_id == "exec-001"
    assert prepared.harness_id == "codex"


def test_no_command_line_delivery_or_automatic_fallback():
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=lease(),
            capabilities=capabilities(),
            method="command_line",
            credential_ids=("openai",),
        )


def test_environment_delivery_requires_explicit_binding():
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=lease(),
            capabilities=capabilities(),
            method="environment",
            credential_ids=("openai",),
            environment_bindings={},
        )


def test_secret_is_absent_from_all_delivery_representations():
    active_lease = lease()
    prepared = prepare_credential_delivery(
        lease=active_lease,
        capabilities=capabilities(),
        method="stdin",
        credential_ids=("openai",),
    )

    rendered = (
        repr(active_lease)
        + str(active_lease)
        + repr(prepared)
        + str(prepared)
        + repr(active_lease.get(
            "openai", execution_id="exec-001", harness_id="codex"
        ))
    )
    assert "sensitive-test-value" not in rendered


def test_closing_lease_invalidates_prepared_delivery():
    active_lease = lease()
    prepared = prepare_credential_delivery(
        lease=active_lease,
        capabilities=capabilities(),
        method="stdin",
        credential_ids=("openai",),
    )

    active_lease.close()

    with pytest.raises(CredentialDeliveryError):
        prepared.get_credential("openai")


def test_prepared_environment_delivery_only_exposes_mapped_value():
    prepared = prepare_credential_delivery(
        lease=lease(),
        capabilities=capabilities(),
        method="environment",
        credential_ids=("openai",),
        environment_bindings={"openai": "OPENAI_API_KEY"},
    )

    value = prepared.get_environment_credential("OPENAI_API_KEY")
    assert value.reveal() == "sensitive-test-value"

    with pytest.raises(CredentialDeliveryError):
        prepared.get_environment_credential("OTHER_SECRET")


def test_lease_does_not_mutate_callers_credential_mapping():
    supplied = {"openai": CredentialValue("sensitive-test-value")}
    active_lease = CredentialLease(
        execution_id="exec-001",
        harness_id="codex",
        credentials=supplied,
        allowed_credential_ids=frozenset({"openai"}),
    )

    active_lease.close()
    assert "openai" in supplied
