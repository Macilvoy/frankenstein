"""Trusted authentication adapters for orchestration identity."""

from .orchestration import (
    OidcOrchestrationRuntime,
    build_oidc_orchestration_runtime,
)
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
    "OidcOrchestrationRuntime",
    "build_oidc_orchestration_runtime",
]
