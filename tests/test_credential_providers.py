import pytest

from core.credentials import (
    CredentialProvider,
    CredentialProviderError,
    CredentialReference,
    CredentialValue,
    EnvironmentCredentialProvider,
)


def make_reference(
    *,
    provider="env",
    key="OPENAI_API_KEY",
):
    return CredentialReference(
        id="openai",
        scope="project",
        provider=provider,
        key=key,
        type="api_key",
    )


def test_environment_provider_resolves_exact_named_variable():
    provider = EnvironmentCredentialProvider(
        {"OPENAI_API_KEY": "test-secret", "OTHER_KEY": "other-secret"}
    )

    result = provider.resolve(make_reference())

    assert isinstance(result, CredentialValue)
    assert result.reveal() == "test-secret"


def test_environment_provider_implements_protocol():
    provider = EnvironmentCredentialProvider({})

    assert isinstance(provider, CredentialProvider)


def test_missing_environment_variable_fails_safely():
    provider = EnvironmentCredentialProvider({})

    with pytest.raises(CredentialProviderError) as exc:
        provider.resolve(make_reference())

    assert "OPENAI_API_KEY" not in str(exc.value)


def test_empty_environment_variable_is_rejected():
    provider = EnvironmentCredentialProvider({"OPENAI_API_KEY": ""})

    with pytest.raises(CredentialProviderError):
        provider.resolve(make_reference())


def test_non_string_environment_value_is_rejected():
    provider = EnvironmentCredentialProvider(
        {"OPENAI_API_KEY": None}
    )

    with pytest.raises(CredentialProviderError):
        provider.resolve(make_reference())


def test_wrong_provider_is_rejected():
    provider = EnvironmentCredentialProvider({})

    with pytest.raises(CredentialProviderError):
        provider.resolve(
            make_reference(provider="os_credential_store")
        )


@pytest.mark.parametrize(
    "key",
    [
        "$OPENAI_API_KEY",
        "${OPENAI_API_KEY}",
        "OPENAI_API_KEY;OTHER",
        "OPENAI-API-KEY",
        "OPENAI API KEY",
    ],
)
def test_environment_provider_rejects_expansion_or_invalid_names(key):
    provider = EnvironmentCredentialProvider(
        {"OPENAI_API_KEY": "test-secret"}
    )

    with pytest.raises(CredentialProviderError):
        provider.resolve(make_reference(key=key))


def test_credential_value_redacts_string_and_repr():
    secret = "highly-sensitive-test-value"
    value = CredentialValue(secret)

    assert secret not in str(value)
    assert secret not in repr(value)
    assert str(value) == "[REDACTED]"
    assert repr(value) == "CredentialValue([REDACTED])"
    assert value.reveal() == secret


def test_provider_error_does_not_expose_backend_exception():
    secret = "sensitive-backend-error"

    class BrokenEnvironment:
        def __getitem__(self, key):
            raise RuntimeError(secret)

    provider = EnvironmentCredentialProvider(BrokenEnvironment())

    with pytest.raises(CredentialProviderError) as exc:
        provider.resolve(make_reference())

    assert secret not in str(exc.value)
    assert exc.value.__cause__ is None


def test_environment_provider_does_not_trim_credential_value():
    secret = "  deliberately-preserved-value  "
    provider = EnvironmentCredentialProvider({"OPENAI_API_KEY": secret})

    assert provider.resolve(make_reference()).reveal() == secret
