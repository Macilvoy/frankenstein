from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from core.control.contracts import ControlCommand
from core.policies.authorization import (
    AuthenticatedPrincipal,
    AuthenticatedPrincipalProvider,
    validate_no_sensitive_data,
)


ControlPolicy = Callable[[ControlCommand, AuthenticatedPrincipal], bool]


class AuthenticatedControlAuthorizer:
    """Bind Control command actors to a trusted authenticated principal.

    The provider is the identity trust anchor. The command's actor field is
    only a claimed subject and is never trusted without an exact match.
    A separate policy callback decides whether that principal may perform
    the specific command.
    """

    def __init__(
        self,
        principal_provider: AuthenticatedPrincipalProvider,
        policy: ControlPolicy,
    ) -> None:
        if principal_provider is None or not callable(
            getattr(principal_provider, "resolve_current_principal", None)
        ):
            raise TypeError("A trusted authenticated-principal provider is required.")
        if not callable(policy):
            raise TypeError("A Control command policy callback is required.")
        self.principal_provider = principal_provider
        self.policy = policy

    def __call__(self, command: ControlCommand) -> bool:
        if not isinstance(command, ControlCommand):
            return False
        try:
            principal = self.principal_provider.resolve_current_principal()
            if not isinstance(principal, AuthenticatedPrincipal):
                return False
            now = datetime.now(timezone.utc)
            if principal.authenticated_at > now or principal.expires_at <= now:
                return False
            if command.actor != principal.subject:
                return False
            validate_no_sensitive_data(
                command.payload, context_label="Control command authorization payload",
            )
            return self.policy(command, principal) is True
        except Exception:
            return False
