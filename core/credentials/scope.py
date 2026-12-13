from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType

from .providers import CredentialProvider
from .references import CredentialReference, CredentialReferenceRegistry


_SCOPE_ORDER = ("task", "session", "project", "user-global")
_SUPPORTED_SCOPES = frozenset(_SCOPE_ORDER)


class CredentialScopeError(ValueError):
    """Raised when a credential cannot be selected within permitted scopes."""


class CredentialProviderRegistry:
    """Explicit provider registry. Providers are never selected automatically."""

    def __init__(self, providers: Iterable[CredentialProvider] = ()) -> None:
        self._providers = {}

        for provider in providers:
            self.register(provider)

    def register(self, provider: CredentialProvider) -> None:
        provider_id = getattr(provider, "provider_id", None)
        resolve = getattr(provider, "resolve", None)

        if (
            not isinstance(provider_id, str)
            or not provider_id
            or not callable(resolve)
        ):
            raise CredentialScopeError("Invalid credential provider.")

        if provider_id in self._providers:
            raise CredentialScopeError(
                f"Credential provider already registered: {provider_id!r}"
            )

        self._providers[provider_id] = provider

    def get(self, provider_id: str) -> CredentialProvider:
        try:
            return self._providers[provider_id]
        except KeyError:
            raise CredentialScopeError(
                "Requested credential provider is not registered."
            ) from None

    @property
    def provider_ids(self) -> tuple[str, ...]:
        return tuple(self._providers)


class CredentialScopeResolver:
    """Select a reference from explicitly permitted, isolated scope registries.

    This class does not authorize access. Its allowed_scopes argument must
    come from an independently authorized execution context.
    """

    def __init__(
        self,
        *,
        user_registry: CredentialReferenceRegistry,
        project_registries: Mapping[str, CredentialReferenceRegistry] | None = None,
    ) -> None:
        if not isinstance(user_registry, CredentialReferenceRegistry):
            raise CredentialScopeError("Invalid user credential registry.")

        projects = {} if project_registries is None else dict(project_registries)

        for project_id, registry in projects.items():
            if not isinstance(project_id, str) or not project_id.strip():
                raise CredentialScopeError("Invalid project registry identity.")
            if not isinstance(registry, CredentialReferenceRegistry):
                raise CredentialScopeError("Invalid project credential registry.")

        self._user_registry = user_registry
        self._project_registries = MappingProxyType(projects)

    @staticmethod
    def _validate_registry_scope(
        reference: CredentialReference,
        expected_scope: str,
    ) -> CredentialReference:
        if reference.scope != expected_scope:
            raise CredentialScopeError(
                "Credential reference scope does not match its registry."
            )
        return reference

    @staticmethod
    def _validate_allowed_scopes(allowed_scopes: Iterable[str]) -> frozenset[str]:
        if isinstance(allowed_scopes, (str, bytes)):
            raise CredentialScopeError("Allowed scopes must be an explicit collection.")

        try:
            scopes = tuple(allowed_scopes)
        except TypeError:
            raise CredentialScopeError(
                "Allowed scopes must be an explicit collection."
            ) from None

        if not all(
            isinstance(scope, str) and scope in _SUPPORTED_SCOPES
            for scope in scopes
        ):
            raise CredentialScopeError("Unsupported credential scope permission.")

        if len(scopes) != len(set(scopes)):
            raise CredentialScopeError("Duplicate credential scope permission.")

        return frozenset(scopes)

    def resolve(
        self,
        credential_id: str,
        *,
        allowed_scopes: Iterable[str],
        project_id: str | None = None,
        task_registry: CredentialReferenceRegistry | None = None,
        session_registry: CredentialReferenceRegistry | None = None,
    ) -> CredentialReference:
        if not isinstance(credential_id, str) or not credential_id:
            raise CredentialScopeError("Invalid logical credential ID.")

        permitted = self._validate_allowed_scopes(allowed_scopes)

        registries = {
            "task": task_registry,
            "session": session_registry,
            "project": (
                self._project_registries.get(project_id)
                if project_id is not None
                else None
            ),
            "user-global": self._user_registry,
        }

        for scope in _SCOPE_ORDER:
            if scope not in permitted:
                continue

            registry = registries[scope]
            if registry is None:
                continue

            if not isinstance(registry, CredentialReferenceRegistry):
                raise CredentialScopeError(
                    f"Invalid {scope} credential registry."
                )

            try:
                reference = registry.get(credential_id)
            except KeyError:
                continue

            return self._validate_registry_scope(reference, scope)

        raise CredentialScopeError(
            "Credential reference is unavailable in the explicitly permitted scopes."
        )
