"""Trusted OIDC composition for authenticated orchestration approvals."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from core.orchestrator.repositories import PostgresTaskRepository
from core.orchestrator.service import OrchestrationService

from .oidc import (
    CurrentIdentityTokenSource,
    OidcAuthenticatedPrincipalProvider,
    OidcIdentityConfig,
    OidcSessionValidator,
)


@dataclass(frozen=True, slots=True)
class OidcOrchestrationRuntime:
    """One consistently wired identity, persistence, and service boundary."""

    identity_provider: OidcAuthenticatedPrincipalProvider
    task_repository: PostgresTaskRepository
    orchestration_service: OrchestrationService


def build_oidc_orchestration_runtime(
    *,
    database: Any,
    config: OidcIdentityConfig,
    token_source: CurrentIdentityTokenSource,
    session_validator: OidcSessionValidator,
    jwks_client: Any | None = None,
    clock=None,
    worker_coordinator: Any | None = None,
    control_service: Any | None = None,
    require_approved_task_analysis: bool = False,
    project_authorization_resolver: Any | None = None,
) -> OidcOrchestrationRuntime:
    """Compose an OIDC-backed service with repository-enforced human identity.

    Token acquisition, JWKS transport, and session/revocation lookup are
    deployment-owned dependencies. This factory never selects an identity
    provider or accepts trust settings from task/request data.

    Authenticated approvals are always enabled for this composition. The
    repository resolves the principal itself for every approval, rejection,
    and revocation operation; the service independently verifies that the
    repository enforces the same boundary.
    """
    if database is None:
        raise ValueError("database is required")
    if not isinstance(config, OidcIdentityConfig):
        raise TypeError("config must be an OidcIdentityConfig")

    if project_authorization_resolver is not None:
        for component_name, component in (
            ("worker_coordinator", worker_coordinator),
            ("control_service", control_service),
        ):
            if component is not None and getattr(
                component, "_project_authorization", None
            ) is not project_authorization_resolver:
                raise ValueError(
                    f"{component_name} must be constructed with the same project authorization resolver"
                )

    identity_provider = OidcAuthenticatedPrincipalProvider(
        config,
        token_source=token_source,
        session_validator=session_validator,
        jwks_client=jwks_client,
        clock=clock,
    )
    task_repository = PostgresTaskRepository(
        database,
        authenticated_principal_provider=identity_provider,
        require_authenticated_approvals=True,
        maximum_approval_authentication_age_seconds=(
            config.maximum_authentication_age_seconds
        ),
        project_authorization_resolver=project_authorization_resolver,
    )
    orchestration_service = OrchestrationService(
        task_repository=task_repository,
        worker_coordinator=worker_coordinator,
        control_service=control_service,
        require_approved_task_analysis=require_approved_task_analysis,
        require_authenticated_approvals=True,
        project_authorization_resolver=project_authorization_resolver,
    )
    return OidcOrchestrationRuntime(
        identity_provider=identity_provider,
        task_repository=task_repository,
        orchestration_service=orchestration_service,
    )
