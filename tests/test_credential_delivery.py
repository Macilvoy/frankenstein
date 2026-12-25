import pytest

from core.credentials.delivery import (
    CredentialDeliveryError,
    HarnessCredentialCapabilities,
)


def make_capabilities(**overrides):
    values = {
        "harness_id": "codex",
        "supported_methods": frozenset({"stdin", "environment"}),
        "environment_allowlist": frozenset({"OPENAI_API_KEY"}),
        "subprocess_environment_control": True,
        "prevents_model_context_exposure": True,
        "execution_isolation": True,
    }
    values.update(overrides)
    return HarnessCredentialCapabilities(**values)


def test_valid_contract():
    capabilities = make_capabilities()
    assert capabilities.supports("stdin")
    assert capabilities.supports("environment")


def test_environment_allowlist_is_enforced():
    capabilities = make_capabilities()
    capabilities.validate_delivery(
        "environment",
        credential_ids=("openai",),
        environment_names=("OPENAI_API_KEY",),
    )


def test_unlisted_environment_variable_rejected():
    capabilities = make_capabilities()
    with pytest.raises(CredentialDeliveryError):
        capabilities.validate_delivery(
            "environment",
            credential_ids=("openai",),
            environment_names=("AWS_SECRET_ACCESS_KEY",),
        )


def test_unsupported_method_rejected():
    capabilities = make_capabilities()
    with pytest.raises(CredentialDeliveryError):
        capabilities.validate_delivery(
            "protected_file",
            credential_ids=("openai",),
        )


def test_model_context_exposure_rejected():
    capabilities = make_capabilities(
        prevents_model_context_exposure=False
    )
    with pytest.raises(CredentialDeliveryError):
        capabilities.validate_delivery(
            "stdin", credential_ids=("openai",)
        )


def test_missing_execution_isolation_rejected():
    capabilities = make_capabilities(execution_isolation=False)
    with pytest.raises(CredentialDeliveryError):
        capabilities.validate_delivery(
            "stdin", credential_ids=("openai",)
        )


@pytest.mark.parametrize("method", ["stdin", "environment"])
def test_missing_subprocess_control_rejected(method):
    capabilities = make_capabilities(
        subprocess_environment_control=False
    )
    arguments = {"credential_ids": ("openai",)}
    if method == "environment":
        arguments["environment_names"] = ("OPENAI_API_KEY",)
    with pytest.raises(CredentialDeliveryError):
        capabilities.validate_delivery(method, **arguments)


def test_environment_method_requires_explicit_names():
    capabilities = make_capabilities()
    with pytest.raises(CredentialDeliveryError):
        capabilities.validate_delivery(
            "environment", credential_ids=("openai",)
        )


def test_environment_names_rejected_for_stdin():
    capabilities = make_capabilities()
    with pytest.raises(CredentialDeliveryError):
        capabilities.validate_delivery(
            "stdin",
            credential_ids=("openai",),
            environment_names=("OPENAI_API_KEY",),
        )


def test_string_is_not_accepted_as_method_collection():
    with pytest.raises(CredentialDeliveryError):
        make_capabilities(supported_methods="stdin")


def test_invalid_method_rejected_at_construction():
    with pytest.raises(CredentialDeliveryError):
        make_capabilities(supported_methods=frozenset({"command_line"}))


def test_duplicate_environment_permission_rejected():
    capabilities = make_capabilities()
    with pytest.raises(CredentialDeliveryError):
        capabilities.validate_delivery(
            "environment",
            credential_ids=("openai",),
            environment_names=("OPENAI_API_KEY", "OPENAI_API_KEY"),
        )


def test_capabilities_are_immutable():
    capabilities = make_capabilities()
    with pytest.raises(AttributeError):
        capabilities.harness_id = "other"


def test_allowlist_requires_environment_support():
    with pytest.raises(CredentialDeliveryError):
        make_capabilities(supported_methods=frozenset({"stdin"}))
