import pytest

from core.credentials.providers import (
    CredentialProviderError,
    CredentialValue,
    OSCredentialStoreProvider,
)
from core.credentials.references import CredentialReference


def make_reference(provider="os_credential_store", key="test-entry"):
    return CredentialReference(
        id="test.credential",
        scope="user-global",
        provider=provider,
        key=key,
    )


class FakeBackend:
    priority = 1

    def __init__(self, value="secret-value", error=None):
        self.value = value
        self.error = error
        self.calls = []

    def get_password(self, service, username):
        self.calls.append((service, username))
        if self.error:
            raise self.error
        return self.value


def test_resolves_from_injected_backend():
    backend = FakeBackend()
    provider = OSCredentialStoreProvider(
        backend=backend,
        platform_name="linux",
    )

    result = provider.resolve(make_reference())

    assert isinstance(result, CredentialValue)
    assert result.reveal() == "secret-value"
    assert str(result) == "[REDACTED]"
    assert backend.calls == [("frankenstein", "test-entry")]


@pytest.mark.parametrize("value", [None, "", 123, b"secret"])
def test_rejects_missing_or_invalid_values(value):
    provider = OSCredentialStoreProvider(
        backend=FakeBackend(value=value),
        platform_name="linux",
    )

    with pytest.raises(CredentialProviderError):
        provider.resolve(make_reference())


def test_rejects_wrong_reference_provider():
    provider = OSCredentialStoreProvider(
        backend=FakeBackend(),
        platform_name="linux",
    )

    with pytest.raises(CredentialProviderError):
        provider.resolve(make_reference(provider="env"))


def test_rejects_non_reference():
    provider = OSCredentialStoreProvider(
        backend=FakeBackend(),
        platform_name="linux",
    )

    with pytest.raises(CredentialProviderError):
        provider.resolve(object())


@pytest.mark.parametrize("priority", [0, -1, None, "1", True])
def test_rejects_unavailable_backend(priority):
    backend = FakeBackend()
    backend.priority = priority

    with pytest.raises(CredentialProviderError):
        OSCredentialStoreProvider(backend=backend)


def test_backend_priority_exception_is_safe():
    class BrokenBackend:
        @property
        def priority(self):
            raise RuntimeError("private backend details")

    with pytest.raises(CredentialProviderError) as error:
        OSCredentialStoreProvider(backend=BrokenBackend())

    assert "private backend details" not in str(error.value)


@pytest.mark.parametrize(
    ("platform_name", "module_name", "class_name"),
    [
        ("win32", "keyring.backends.Windows", "WinVaultKeyring"),
        ("darwin", "keyring.backends.macOS", "Keyring"),
        ("linux", "keyring.backends.SecretService", "Keyring"),
    ],
)
def test_selects_explicit_native_backend(
    monkeypatch, platform_name, module_name, class_name
):
    import importlib

    backend = FakeBackend()

    class FakeModule:
        pass

    setattr(FakeModule, class_name, lambda: backend)

    calls = []

    def fake_import(name):
        calls.append(name)
        if name == module_name:
            return FakeModule
        raise ImportError("not available")

    monkeypatch.setattr(importlib, "import_module", fake_import)

    provider = OSCredentialStoreProvider(platform_name=platform_name)

    assert provider._backend is backend
    assert calls == [module_name]


def test_rejects_unsupported_platform():
    with pytest.raises(CredentialProviderError):
        OSCredentialStoreProvider(platform_name="unsupported")


def test_native_backend_import_failure_fails_closed(monkeypatch):
    import importlib

    def fake_import(name):
        raise ImportError("private dependency details")

    monkeypatch.setattr(importlib, "import_module", fake_import)

    with pytest.raises(CredentialProviderError) as error:
        OSCredentialStoreProvider(platform_name="linux")

    assert "private dependency details" not in str(error.value)

class MutableFakeBackend(FakeBackend):
    def __init__(self, value="secret-value", error=None):
        super().__init__(value=value, error=error)
        self.set_calls = []
        self.delete_calls = []

    def set_password(self, service, username, value):
        self.set_calls.append((service, username, value))
        self.value = value

    def delete_password(self, service, username):
        self.delete_calls.append((service, username))
        self.value = None


def test_os_provider_exposes_optional_mutation_capability():
    from core.credentials.providers import CredentialProviderMutator

    provider = OSCredentialStoreProvider(
        backend=MutableFakeBackend(), platform_name="linux"
    )
    assert isinstance(provider, CredentialProviderMutator)


def test_os_provider_can_update_entry():
    backend = MutableFakeBackend()
    provider = OSCredentialStoreProvider(
        backend=backend, platform_name="linux"
    )
    provider.set(make_reference(), "replacement-secret")
    assert backend.set_calls == [
        ("frankenstein", "test-entry", "replacement-secret")
    ]
    assert provider.resolve(make_reference()).reveal() == "replacement-secret"


def test_os_provider_can_delete_entry():
    backend = MutableFakeBackend()
    provider = OSCredentialStoreProvider(
        backend=backend, platform_name="linux"
    )
    provider.delete(make_reference())
    assert backend.delete_calls == [("frankenstein", "test-entry")]
    with pytest.raises(CredentialProviderError):
        provider.resolve(make_reference())


def test_os_provider_rejects_mutation_without_backend_support():
    provider = OSCredentialStoreProvider(
        backend=FakeBackend(), platform_name="linux"
    )
    with pytest.raises(CredentialProviderError):
        provider.set(make_reference(), "replacement-secret")
    with pytest.raises(CredentialProviderError):
        provider.delete(make_reference())


@pytest.mark.parametrize("value", ["", None, 123])
def test_os_provider_rejects_invalid_replacement_values(value):
    provider = OSCredentialStoreProvider(
        backend=MutableFakeBackend(), platform_name="linux"
    )
    with pytest.raises(CredentialProviderError):
        provider.set(make_reference(), value)


def test_os_provider_mutation_errors_do_not_expose_backend_details():
    secret = "private-backend-detail"

    class BrokenMutationBackend(MutableFakeBackend):
        def set_password(self, service, username, value):
            raise RuntimeError(secret)

        def delete_password(self, service, username):
            raise RuntimeError(secret)

    provider = OSCredentialStoreProvider(
        backend=BrokenMutationBackend(), platform_name="linux"
    )
    with pytest.raises(CredentialProviderError) as error:
        provider.set(make_reference(), "replacement")
    assert secret not in str(error.value)
    assert error.value.__cause__ is None

    with pytest.raises(CredentialProviderError) as error:
        provider.delete(make_reference())
    assert secret not in str(error.value)
    assert error.value.__cause__ is None


def test_environment_provider_does_not_expose_mutation_capabilities():
    from core.credentials.providers import (
        CredentialProviderDeleter,
        CredentialProviderMutator,
        EnvironmentCredentialProvider,
    )

    provider = EnvironmentCredentialProvider({})
    assert not isinstance(provider, CredentialProviderMutator)
    assert not isinstance(provider, CredentialProviderDeleter)
