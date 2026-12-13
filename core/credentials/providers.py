from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from typing import Mapping, Protocol, runtime_checkable

from .references import CredentialReference


_ENVIRONMENT_KEY = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class CredentialProviderError(RuntimeError):
    """A safe, non-secret-bearing credential provider failure."""


class TransientCredentialProviderError(CredentialProviderError):
    """Provider failure explicitly marked safe to retry."""


@dataclass(frozen=True, slots=True, repr=False)
class CredentialValue:
    """A runtime credential value with deliberately redacted representations."""

    _value: str = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if not isinstance(self._value, str) or not self._value:
            raise ValueError("Credential values must be non-empty strings.")

    def reveal(self) -> str:
        """Explicitly expose the value to trusted delivery code."""
        return self._value

    def __repr__(self) -> str:
        return "CredentialValue([REDACTED])"

    def __str__(self) -> str:
        return "[REDACTED]"


@runtime_checkable
class CredentialProvider(Protocol):
    """Read-only interface implemented by credential storage providers."""

    provider_id: str

    def resolve(self, reference: CredentialReference) -> CredentialValue:
        """Resolve a validated reference into a protected runtime value."""
        ...


@runtime_checkable
class CredentialProviderMutator(Protocol):
    """Optional capability for explicitly authorized provider updates."""

    provider_id: str

    def set(self, reference: CredentialReference, value: str) -> None:
        ...


@runtime_checkable
class CredentialProviderDeleter(Protocol):
    """Optional capability for explicitly authorized provider deletion."""

    provider_id: str

    def delete(self, reference: CredentialReference) -> None:
        ...


class EnvironmentCredentialProvider:
    """Resolve credentials from one explicitly named environment variable."""

    provider_id = "env"

    def __init__(self, environ: Mapping[str, str] | None = None) -> None:
        self._environment = os.environ if environ is None else environ

    def check_available(self, reference: CredentialReference) -> bool:
        """Check whether the named environment variable is populated."""
        if (
            not isinstance(reference, CredentialReference)
            or reference.provider != self.provider_id
            or not _ENVIRONMENT_KEY.fullmatch(reference.key)
        ):
            return False
        try:
            value = self._environment.get(reference.key)
            return isinstance(value, str) and bool(value)
        except Exception:
            return False

    def resolve(self, reference: CredentialReference) -> CredentialValue:
        if not isinstance(reference, CredentialReference):
            raise CredentialProviderError(
                "Environment provider requires a credential reference."
            )

        if reference.provider != self.provider_id:
            raise CredentialProviderError(
                "Credential reference uses a different provider."
            )

        if not _ENVIRONMENT_KEY.fullmatch(reference.key):
            raise CredentialProviderError(
                "Environment credential key is not a valid variable name."
            )

        try:
            value = self._environment[reference.key]
        except KeyError:
            raise CredentialProviderError(
                "Required environment credential is unavailable."
            ) from None
        except Exception:
            raise CredentialProviderError(
                "Environment credential lookup failed."
            ) from None

        if not isinstance(value, str) or value == "":
            raise CredentialProviderError(
                "Environment credential is empty or invalid."
            )

        return CredentialValue(value)

class OSCredentialStoreProvider:
    """Resolve credentials using an explicitly selected native OS store.

    No automatic backend selection or insecure fallback is permitted.
    The OS-store entry is addressed by service="frankenstein" and
    username=reference.key.
    """

    provider_id = "os_credential_store"
    SERVICE_NAME = "frankenstein"

    def __init__(self, *, backend=None, platform_name=None):
        import importlib
        import sys

        self._platform = platform_name or sys.platform

        if backend is None:
            backend = self._create_native_backend(importlib)

        self._backend = backend

        try:
            priority = self._backend.priority
        except Exception:
            raise CredentialProviderError(
                "Native OS credential store is unavailable."
            ) from None

        if (
            isinstance(priority, bool)
            or not isinstance(priority, (int, float))
            or priority <= 0
        ):
            raise CredentialProviderError(
                "Native OS credential store is unavailable."
            )

        if not callable(getattr(self._backend, "get_password", None)):
            raise CredentialProviderError(
                "Native OS credential store backend is invalid."
            )

    def _create_native_backend(self, importlib):
        backend_targets = {
            "win32": ("keyring.backends.Windows", "WinVaultKeyring"),
            "darwin": ("keyring.backends.macOS", "Keyring"),
            "linux": ("keyring.backends.SecretService", "Keyring"),
        }

        target = backend_targets.get(self._platform)
        if target is None:
            raise CredentialProviderError(
                "No supported native credential store exists for this platform."
            )

        module_name, class_name = target

        try:
            module = importlib.import_module(module_name)
            backend_class = getattr(module, class_name)
            return backend_class()
        except Exception:
            raise CredentialProviderError(
                "Native OS credential store is unavailable."
            ) from None

    def check_available(self, reference: CredentialReference) -> bool:
        """Check backend readiness without retrieving a credential."""
        try:
            self._validate_reference(reference)
            priority = self._backend.priority
            return (
                not isinstance(priority, bool)
                and isinstance(priority, (int, float))
                and priority > 0
                and callable(getattr(self._backend, "get_password", None))
            )
        except Exception:
            return False

    def resolve(self, reference: CredentialReference) -> CredentialValue:
        self._validate_reference(reference)

        try:
            value = self._backend.get_password(
                self.SERVICE_NAME,
                reference.key,
            )
        except Exception:
            raise CredentialProviderError(
                "OS credential store lookup failed."
            ) from None

        if not isinstance(value, str) or value == "":
            raise CredentialProviderError(
                "Required OS credential is unavailable or empty."
            )

        return CredentialValue(value)


    def set(self, reference: CredentialReference, value: str) -> None:
        """Update an OS-store entry through an explicit optional capability."""
        self._validate_reference(reference)
        if not isinstance(value, str) or not value:
            raise CredentialProviderError(
                "Replacement credential value must be a non-empty string."
            )
        setter = getattr(self._backend, "set_password", None)
        if not callable(setter):
            raise CredentialProviderError(
                "OS credential store does not support credential updates."
            )
        try:
            setter(self.SERVICE_NAME, reference.key, value)
        except Exception:
            raise CredentialProviderError(
                "OS credential store update failed."
            ) from None

    def delete(self, reference: CredentialReference) -> None:
        """Delete an OS-store entry through an explicit optional capability."""
        self._validate_reference(reference)
        deleter = getattr(self._backend, "delete_password", None)
        if not callable(deleter):
            raise CredentialProviderError(
                "OS credential store does not support credential deletion."
            )
        try:
            deleter(self.SERVICE_NAME, reference.key)
        except Exception:
            raise CredentialProviderError(
                "OS credential store deletion failed."
            ) from None

    def _validate_reference(self, reference: CredentialReference) -> None:
        if not isinstance(reference, CredentialReference):
            raise CredentialProviderError(
                "OS credential provider requires a credential reference."
            )
        if reference.provider != self.provider_id:
            raise CredentialProviderError(
                "Credential reference uses a different provider."
            )

