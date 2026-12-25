"""Explicit trusted deployment composition for the fixed GitHub metadata broker.

Configuration files contain credential references and authorization rules only;
provider values are resolved at runtime and are never loaded from these files.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.authorization import CredentialAuthorizer, CredentialAuthorizationRequest
from core.credentials.lifecycle_manager import CredentialLifecycleManager
from core.credentials.broker_github import (
    GitHubRepositoryMetadataOperation,
    GitHubRepositoryRegistration,
    _validate_project_operation_binding,
)
from core.credentials.leases import CredentialLeaseRegistry
from core.credentials.providers import CredentialProvider
from core.credentials.references import (
    CredentialReferenceRegistry,
    load_credential_references,
)
from core.credentials.resolver import CredentialResolver
from core.credentials.scope import CredentialProviderRegistry, CredentialScopeResolver
from core.credentials.state import CredentialLifecycleStorage
from core.credentials.policy_config import load_credential_policies


class GitHubBrokerDeploymentError(RuntimeError):
    """Trusted GitHub broker deployment inputs are incomplete or inconsistent."""


def create_project_github_repository_metadata_operation(
    *,
    project_id: str,
    owner: str,
    repository: str,
    credential_id: str,
    references_config: str | Path,
    authorization_policy_config: str | Path,
    providers: Iterable[CredentialProvider],
    lifecycle_directory: str | Path,
    audit_directory: str | Path,
    http_get=None,
) -> GitHubRepositoryMetadataOperation:
    """Build one fully project-bound operation from trusted deployment inputs.

    The caller must supply paths from an installer/application-controlled
    configuration location and explicitly select credential providers. The
    reference file is narrowed to the one requested project credential before
    the resolver is created. This function does not mutate harness config or
    enable the supervisor broker.
    """
    registration = GitHubRepositoryRegistration(
        project_id=project_id,
        owner=owner,
        repository=repository,
        credential_id=credential_id,
    )
    try:
        loaded_references = load_credential_references(references_config)
        reference = loaded_references.get(credential_id)
        if reference.scope != "project":
            raise GitHubBrokerDeploymentError(
                "GitHub broker credential must use project scope."
            )
        project_references = CredentialReferenceRegistry((reference,))

        policies = load_credential_policies(authorization_policy_config)
        project_policy = policies.get("project_policy")
        if not any(
            rule.get("project_id") == project_id
            and rule.get("credential_id") == credential_id
            and rule.get("operation") == "github.repository.read_metadata.v1"
            for rule in getattr(project_policy, "rules", ())
        ):
            raise GitHubBrokerDeploymentError(
                "Project authorization does not permit this registered credential operation."
            )
        authorizer = CredentialAuthorizer(**policies)
        provider_registry = CredentialProviderRegistry(tuple(providers))
        provider_registry.get(reference.provider)

        lifecycle_storage = CredentialLifecycleStorage(
            lifecycle_directory,
            permitted_scope="project",
            owner_id=project_id,
        )
        audit_storage = CredentialAuditStorage(
            audit_directory,
            scope="project",
            owner_id=project_id,
        )
        resolver = CredentialResolver(
            scope_resolver=CredentialScopeResolver(
                user_registry=CredentialReferenceRegistry(()),
                project_registries={project_id: project_references},
            ),
            authorizer=authorizer,
            provider_registry=provider_registry,
            lifecycle_storages={"project": lifecycle_storage},
            lease_registry=CredentialLeaseRegistry(),
        )
        operation = GitHubRepositoryMetadataOperation(
            registration=registration,
            resolver=resolver,
            audit_storage=audit_storage,
            http_get=http_get,
        )
        if not _validate_project_operation_binding(operation, project_id):
            raise GitHubBrokerDeploymentError(
                "GitHub broker credential dependency graph is incomplete."
            )
        return operation
    except GitHubBrokerDeploymentError:
        raise
    except Exception:
        raise GitHubBrokerDeploymentError(
            "Trusted GitHub broker deployment inputs are unavailable or invalid."
        ) from None



def initialize_project_github_broker_credential(
    *,
    operation: GitHubRepositoryMetadataOperation,
    request: CredentialAuthorizationRequest,
):
    """Explicitly initialize the operation's credential under all four policies.

    Initialization is deliberately separate from deployment composition. The
    supplied request must identify the same project and credential and use the
    lifecycle operation name; every authorization layer must explicitly allow
    it. Provider validation, durable lifecycle creation, and audit barriers are
    delegated to CredentialLifecycleManager.
    """
    try:
        if not isinstance(operation, GitHubRepositoryMetadataOperation):
            raise GitHubBrokerDeploymentError("Invalid GitHub broker operation.")
        if not isinstance(request, CredentialAuthorizationRequest):
            raise GitHubBrokerDeploymentError("Invalid lifecycle authorization request.")
        registration = operation.registration
        if (
            request.operation != "initialize"
            or request.credential_id != registration.credential_id
            or request.project_id != registration.project_id
        ):
            raise GitHubBrokerDeploymentError(
                "Lifecycle initialization request does not match the broker registration."
            )
        reference = operation.resolver.scope_resolver.resolve(
            registration.credential_id,
            allowed_scopes=("project",),
            project_id=registration.project_id,
        )
        manager = CredentialLifecycleManager(
            storage=operation.resolver.lifecycle_storages["project"],
            authorizer=operation.resolver.authorizer,
            provider_registry=operation.resolver.provider_registry,
            lease_registry=operation.resolver.lease_registry,
            audit_storage=operation.audit_storage,
        )
        return manager.initialize(reference, request)
    except GitHubBrokerDeploymentError:
        raise
    except Exception:
        raise GitHubBrokerDeploymentError(
            "GitHub broker credential lifecycle initialization failed."
        ) from None



def revoke_project_github_broker_credential(
    *,
    operation: GitHubRepositoryMetadataOperation,
    request: CredentialAuthorizationRequest,
):
    """Revoke the registered project credential and invalidate active leases."""
    try:
        if not isinstance(operation, GitHubRepositoryMetadataOperation):
            raise GitHubBrokerDeploymentError("Invalid GitHub broker operation.")
        if not isinstance(request, CredentialAuthorizationRequest):
            raise GitHubBrokerDeploymentError("Invalid lifecycle authorization request.")
        registration = operation.registration
        if (
            request.operation != "revoke"
            or request.credential_id != registration.credential_id
            or request.project_id != registration.project_id
        ):
            raise GitHubBrokerDeploymentError(
                "Lifecycle revocation request does not match the broker registration."
            )
        reference = operation.resolver.scope_resolver.resolve(
            registration.credential_id,
            allowed_scopes=("project",),
            project_id=registration.project_id,
        )
        manager = CredentialLifecycleManager(
            storage=operation.resolver.lifecycle_storages["project"],
            authorizer=operation.resolver.authorizer,
            provider_registry=operation.resolver.provider_registry,
            lease_registry=operation.resolver.lease_registry,
            audit_storage=operation.audit_storage,
        )
        return manager.revoke(reference, request)
    except GitHubBrokerDeploymentError:
        raise
    except Exception:
        raise GitHubBrokerDeploymentError(
            "GitHub broker credential lifecycle revocation failed."
        ) from None
