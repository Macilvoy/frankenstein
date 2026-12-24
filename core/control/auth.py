from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable
import unicodedata

from core.control.contracts import ControlCommand
from core.policies.authorization import (
    AuthenticatedPrincipal,
    AuthenticatedPrincipalProvider,
    validate_no_sensitive_data,
)


ControlPolicy = Callable[[ControlCommand, AuthenticatedPrincipal], bool]


@dataclass(frozen=True, slots=True, init=False)
class ControlCommandPolicy:
    """Immutable explicit allowlist bound to trusted principal provenance."""

    allowed_commands: frozenset[str]
    trusted_issuers: frozenset[str]
    trusted_provider_ids: frozenset[str]
    allowed_subjects: frozenset[str] | None

    def __init__(
        self,
        *,
        allowed_commands: frozenset[str] | set[str] | tuple[str, ...],
        trusted_issuers: frozenset[str] | set[str] | tuple[str, ...],
        trusted_provider_ids: frozenset[str] | set[str] | tuple[str, ...],
        allowed_subjects: frozenset[str] | set[str] | tuple[str, ...] | None = None,
    ) -> None:
        object.__setattr__(
            self, "allowed_commands", self._validated_set(allowed_commands, "allowed_commands"),
        )
        object.__setattr__(
            self, "trusted_issuers", self._validated_set(trusted_issuers, "trusted_issuers"),
        )
        object.__setattr__(
            self, "trusted_provider_ids",
            self._validated_set(trusted_provider_ids, "trusted_provider_ids"),
        )
        object.__setattr__(
            self, "allowed_subjects",
            None if allowed_subjects is None
            else self._validated_set(allowed_subjects, "allowed_subjects"),
        )

    @staticmethod
    def _validated_set(values, label: str) -> frozenset[str]:
        if isinstance(values, str):
            raise TypeError(f"{label} must be a collection of strings.")
        try:
            items = tuple(values)
        except TypeError as exc:
            raise TypeError(f"{label} must be a collection of strings.") from exc
        if any(
            not isinstance(item, str) or not item.strip() or item != item.strip()
            or len(item) > 256 or any(unicodedata.category(char) in {"Cc", "Cf"} for char in item)
            for item in items
        ):
            raise ValueError(f"{label} contains an invalid value.")
        return frozenset(items)

    def __call__(self, command: ControlCommand, principal: AuthenticatedPrincipal) -> bool:
        if not isinstance(command, ControlCommand) or not isinstance(principal, AuthenticatedPrincipal):
            return False
        return (
            command.name in self.allowed_commands
            and principal.issuer in self.trusted_issuers
            and principal.provider_id in self.trusted_provider_ids
            and (self.allowed_subjects is None or principal.subject in self.allowed_subjects)
        )


@dataclass(frozen=True, slots=True, init=False)
class AuthenticatedControlAuthorizer:
    """Bind Control command actors to a trusted authenticated principal.

    The provider is the identity trust anchor. The command's actor field is
    only a claimed subject and is never trusted without an exact match.
    A separate policy callback decides whether that principal may perform
    the specific command.
    """

    principal_provider: AuthenticatedPrincipalProvider
    policy: ControlPolicy
    max_authentication_age: timedelta

    def __init__(
        self,
        principal_provider: AuthenticatedPrincipalProvider,
        policy: ControlPolicy,
        *,
        max_authentication_age: timedelta = timedelta(minutes=5),
    ) -> None:
        if principal_provider is None or not callable(
            getattr(principal_provider, "resolve_current_principal", None)
        ):
            raise TypeError("A trusted authenticated-principal provider is required.")
        if not callable(policy):
            raise TypeError("A Control command policy callback is required.")
        if (
            not isinstance(max_authentication_age, timedelta)
            or max_authentication_age <= timedelta(0)
            or max_authentication_age > timedelta(minutes=5)
        ):
            raise ValueError("max_authentication_age must be positive and no longer than five minutes.")
        object.__setattr__(self, "principal_provider", principal_provider)
        object.__setattr__(self, "policy", policy)
        object.__setattr__(self, "max_authentication_age", max_authentication_age)

    def __call__(self, command: ControlCommand) -> bool:
        if not isinstance(command, ControlCommand):
            return False
        try:
            principal = self.principal_provider.resolve_current_principal()
            if not isinstance(principal, AuthenticatedPrincipal):
                return False
            now = datetime.now(timezone.utc)
            if (
                principal.authenticated_at > now
                or principal.expires_at <= now
                or now - principal.authenticated_at > self.max_authentication_age
            ):
                return False
            if command.actor != principal.subject:
                return False
            validate_no_sensitive_data(
                command.payload, context_label="Control command authorization payload",
            )
            return self.policy(command, principal) is True
        except Exception:
            return False
