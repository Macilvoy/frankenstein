"""Trusted authentication adapters for orchestration identity."""

from .oidc import (
    CurrentIdentityTokenSource,
    OidcAuthenticatedPrincipalProvider,
    OidcAuthenticationError,
    OidcIdentityConfig,
    OidcSessionValidator,
)

__all__ = [
    "CurrentIdentityTokenSource",
    "OidcAuthenticatedPrincipalProvider",
    "OidcAuthenticationError",
    "OidcIdentityConfig",
    "OidcSessionValidator",
]
