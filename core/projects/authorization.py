"""Project authorization against trusted registry and checkout state.

Project IDs and checkout IDs supplied by a task are selectors only. They never
establish trust: every resolution loads the registered project/location,
verifies the current checkout manifest, and asks a deployment-owned policy
about the authenticated principal.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from uuid import UUID

from core.policies.authorization import (
    AuthenticatedPrincipal,
    AuthenticatedPrincipalProvider,
)
from core.orchestrator.models import TaskRequest
from core.projects.location_models import ProjectLocationSnapshot
from core.projects.location_registry import (
    ProjectLocationRegistry,
    ProjectLocationRegistryError,
)


class ProjectAuthorizationError(PermissionError):
    """Base error for project-scope resolution or authorization failures."""


class ProjectContextUnavailableError(ProjectAuthorizationError):
    """The requested project or checkout is not trusted and available."""


class ProjectAccessDeniedError(ProjectAuthorizationError):
    """The authenticated principal is not authorized for the project."""


class ProjectAccessPolicy(Protocol):
    """Deployment-owned project membership and access policy."""

    def is_project_allowed(
        self, principal: AuthenticatedPrincipal, project_id: str
    ) -> bool:
        """Return literal True only when this principal may access the project."""
        ...


@dataclass(frozen=True, slots=True)
class ProjectAuthorizationContext:
    """Verified, request-scoped project and checkout authorization result."""

    principal: AuthenticatedPrincipal
    snapshot: ProjectLocationSnapshot


class ProjectAuthorizationResolver:
    """Resolve project selectors into verified, policy-authorized context."""

    def __init__(
        self,
        *,
        registry: ProjectLocationRegistry,
        principal_provider: AuthenticatedPrincipalProvider,
        access_policy: ProjectAccessPolicy,
        maximum_authentication_age_seconds: int = 300,
        clock=None,
    ) -> None:
        if registry is None or not callable(getattr(registry, "get", None)):
            raise TypeError("A trusted project location registry is required")
        if not callable(
            getattr(principal_provider, "resolve_current_principal", None)
        ):
            raise TypeError("A trusted authenticated-principal provider is required")
        if not callable(getattr(access_policy, "is_project_allowed", None)):
            raise TypeError("A deployment-owned project access policy is required")
        if (
            isinstance(maximum_authentication_age_seconds, bool)
            or not isinstance(maximum_authentication_age_seconds, int)
            or not 1 <= maximum_authentication_age_seconds <= 3600
        ):
            raise ValueError("maximum authentication age must be 1..3600 seconds")
        self._registry = registry
        self._principal_provider = principal_provider
        self._access_policy = access_policy
        self._maximum_authentication_age_seconds = (
            maximum_authentication_age_seconds
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def _principal(self) -> AuthenticatedPrincipal:
        try:
            principal = self._principal_provider.resolve_current_principal()
        except Exception as exc:
            raise ProjectAuthorizationError(
                f"Authenticated-principal resolution failed: {type(exc).__name__}"
            ) from exc
        if not isinstance(principal, AuthenticatedPrincipal):
            raise ProjectAuthorizationError(
                "Authentication provider returned an invalid principal"
            )

        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None:
            raise ProjectAuthorizationError("Authorization clock is invalid")
        now = now.astimezone(timezone.utc)
        authenticated_at = principal.authenticated_at.astimezone(timezone.utc)
        expires_at = principal.expires_at.astimezone(timezone.utc)
        age = (now - authenticated_at).total_seconds()
        if age < -30:
            raise ProjectAuthorizationError(
                "Authenticated principal timestamp is in the future"
            )
        if age > self._maximum_authentication_age_seconds:
            raise ProjectAuthorizationError(
                "Authenticated principal is too old for project access"
            )
        if expires_at <= now:
            raise ProjectAuthorizationError("Authenticated principal has expired")
        return principal

    def resolve(
        self,
        project_id: str,
        checkout_id: str | UUID | None = None,
    ) -> ProjectAuthorizationContext:
        """Authorize a project and resolve its current registered checkout.

        A missing checkout selector means the registry's active checkout. An
        explicit selector must parse as a UUID and belong to that same project.
        The checkout is accepted only when its path and manifest fingerprint
        still match the registry record.
        """
        if not isinstance(project_id, str) or not project_id.strip():
            raise ProjectContextUnavailableError("A project ID is required")

        try:
            project = self._registry.get(project_id)
            if checkout_id is None:
                location_id = project.active_location_id
                if location_id is None:
                    raise ProjectContextUnavailableError(
                        "Project has no active registered checkout"
                    )
            else:
                try:
                    location_id = (
                        checkout_id
                        if isinstance(checkout_id, UUID)
                        else UUID(checkout_id)
                    )
                except (ValueError, TypeError, AttributeError) as exc:
                    raise ProjectContextUnavailableError(
                        "Checkout selector is not a valid registered location ID"
                    ) from exc

            location = project.get_location(location_id)
            if location is None:
                raise ProjectContextUnavailableError(
                    "Checkout is not registered to the selected project"
                )
            status = self._registry.get_location_status(project_id, location_id)
            if status.status != "available":
                raise ProjectContextUnavailableError(
                    f"Registered checkout is not verified and available: {status.status}"
                )
            snapshot = self._registry.get_snapshot(project_id, location_id)
            if (
                snapshot.location_id != location.location_id
                or snapshot.canonical_path != location.canonical_path
            ):
                raise ProjectContextUnavailableError(
                    "Registered checkout changed during authorization"
                )
        except ProjectAuthorizationError:
            raise
        except ProjectLocationRegistryError as exc:
            raise ProjectContextUnavailableError(
                f"Trusted project registry rejected the context: {type(exc).__name__}"
            ) from exc
        except Exception as exc:
            raise ProjectContextUnavailableError(
                f"Trusted project context could not be resolved: {type(exc).__name__}"
            ) from exc

        principal = self._principal()
        try:
            allowed = self._access_policy.is_project_allowed(
                principal, project_id
            )
        except Exception as exc:
            raise ProjectAuthorizationError(
                f"Project access policy failed: {type(exc).__name__}"
            ) from exc
        if allowed is not True:
            raise ProjectAccessDeniedError(
                "Authenticated principal is not authorized for this project"
            )
        return ProjectAuthorizationContext(
            principal=principal,
            snapshot=snapshot,
        )

    def authorize_request(
        self, request: TaskRequest
    ) -> ProjectAuthorizationContext:
        """Authorize the project/checkout selectors captured in a task request."""
        if not isinstance(request, TaskRequest):
            raise TypeError("request must be a TaskRequest")
        return self.resolve(request.project_id, request.checkout_id)
