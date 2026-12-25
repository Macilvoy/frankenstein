import pytest

from core.credentials.delivery import (
    CredentialDeliveryError,
    HarnessCredentialCapabilities,
)
from core.credentials.leases import CredentialLease
from core.credentials.preparation import prepare_credential_delivery
from core.credentials.providers import CredentialValue


def make_lease():
    return CredentialLease(
        execution_id="exec-001",
        harness_id="codex",
        credentials={
            "openai": CredentialValue("secret-one"),
            "github": CredentialValue("secret-two"),
        },
        allowed_credential_ids=frozenset({"openai", "github"}),
    )


def make_capabilities():
    return HarnessCredentialCapabilities(
        harness_id="codex",
        supported_methods=frozenset({"stdin", "environment"}),
        environment_allowlist=frozenset({
            "OPENAI_API_KEY", "GITHUB_TOKEN"
        }),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )


def test_prepare_stdin_delivery():
    prepared = prepare_credential_delivery(
        lease=make_lease(),
        capabilities=make_capabilities(),
        method="stdin",
        credential_ids=("openai",),
    )
    assert prepared.method == "stdin"
    assert prepared.get_credential("openai").reveal() == "secret-one"


def test_prepare_environment_delivery():
    prepared = prepare_credential_delivery(
        lease=make_lease(),
        capabilities=make_capabilities(),
        method="environment",
        credential_ids=("openai", "github"),
        environment_bindings={
            "openai": "OPENAI_API_KEY",
            "github": "GITHUB_TOKEN",
        },
    )
    assert (
        prepared.get_environment_credential("OPENAI_API_KEY").reveal()
        == "secret-one"
    )


def test_unlisted_environment_variable_rejected():
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=make_lease(),
            capabilities=make_capabilities(),
            method="environment",
            credential_ids=("openai",),
            environment_bindings={"openai": "AWS_SECRET"},
        )


def test_missing_environment_binding_rejected():
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=make_lease(),
            capabilities=make_capabilities(),
            method="environment",
            credential_ids=("openai",),
        )


def test_duplicate_environment_names_rejected():
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=make_lease(),
            capabilities=make_capabilities(),
            method="environment",
            credential_ids=("openai", "github"),
            environment_bindings={
                "openai": "OPENAI_API_KEY",
                "github": "OPENAI_API_KEY",
            },
        )


def test_credentials_outside_lease_allowlist_rejected():
    lease = CredentialLease(
        execution_id="exec-001",
        harness_id="codex",
        credentials={"openai": CredentialValue("secret")},
        allowed_credential_ids=frozenset({"openai"}),
    )
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=lease,
            capabilities=make_capabilities(),
            method="stdin",
            credential_ids=("github",),
        )


def test_missing_credential_value_rejected():
    lease = CredentialLease(
        execution_id="exec-001",
        harness_id="codex",
        credentials={},
        allowed_credential_ids=frozenset({"openai"}),
    )
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=lease,
            capabilities=make_capabilities(),
            method="stdin",
            credential_ids=("openai",),
        )


def test_harness_mismatch_rejected():
    capabilities = HarnessCredentialCapabilities(
        harness_id="other",
        supported_methods=frozenset({"stdin"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=make_lease(),
            capabilities=capabilities,
            method="stdin",
            credential_ids=("openai",),
        )


def test_closed_lease_rejected():
    lease = make_lease()
    lease.close()
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=lease,
            capabilities=make_capabilities(),
            method="stdin",
            credential_ids=("openai",),
        )


def test_empty_credential_request_rejected():
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=make_lease(),
            capabilities=make_capabilities(),
            method="stdin",
            credential_ids=(),
        )


def test_duplicate_credential_ids_rejected():
    with pytest.raises(CredentialDeliveryError):
        prepare_credential_delivery(
            lease=make_lease(),
            capabilities=make_capabilities(),
            method="stdin",
            credential_ids=("openai", "openai"),
        )


def test_environment_access_not_available_for_stdin():
    prepared = prepare_credential_delivery(
        lease=make_lease(),
        capabilities=make_capabilities(),
        method="stdin",
        credential_ids=("openai",),
    )
    with pytest.raises(CredentialDeliveryError):
        prepared.get_environment_credential("OPENAI_API_KEY")


def test_unbound_environment_variable_rejected():
    prepared = prepare_credential_delivery(
        lease=make_lease(),
        capabilities=make_capabilities(),
        method="environment",
        credential_ids=("openai",),
        environment_bindings={"openai": "OPENAI_API_KEY"},
    )
    with pytest.raises(CredentialDeliveryError):
        prepared.get_environment_credential("GITHUB_TOKEN")


def test_prepared_delivery_fails_after_lease_closes():
    lease = make_lease()
    prepared = prepare_credential_delivery(
        lease=lease,
        capabilities=make_capabilities(),
        method="stdin",
        credential_ids=("openai",),
    )
    lease.close()
    with pytest.raises(CredentialDeliveryError):
        prepared.get_credential("openai")


def test_representation_does_not_expose_values():
    prepared = prepare_credential_delivery(
        lease=make_lease(),
        capabilities=make_capabilities(),
        method="stdin",
        credential_ids=("openai",),
    )
    assert "secret-one" not in repr(prepared)
    assert "secret-two" not in str(prepared)


def test_environment_bindings_are_immutable():
    prepared = prepare_credential_delivery(
        lease=make_lease(),
        capabilities=make_capabilities(),
        method="environment",
        credential_ids=("openai",),
        environment_bindings={"openai": "OPENAI_API_KEY"},
    )
    with pytest.raises(TypeError):
        prepared.environment_bindings["openai"] = "OTHER"



def test_prepared_delivery_close_closes_its_execution_lease():
    lease = make_lease()
    prepared = prepare_credential_delivery(
        lease=lease,
        capabilities=make_capabilities(),
        method="stdin",
        credential_ids=("openai",),
    )

    prepared.close()

    assert lease.closed
    with pytest.raises(CredentialDeliveryError):
        prepared.get_credential("openai")
