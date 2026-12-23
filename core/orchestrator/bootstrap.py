"""Explicit, local-first PostgreSQL bootstrap composition."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from core.credentials.authorization import (
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)
from core.credentials.leases import CredentialLease
from core.credentials.policy_config import load_credential_policies
from core.credentials.providers import OSCredentialStoreProvider
from core.credentials.references import load_credential_references
from core.credentials.resolver import CredentialResolver
from core.credentials.scope import (
    CredentialProviderRegistry,
    CredentialScopeResolver,
)
from core.orchestrator.database import (
    DatabaseRuntime,
    load_database_settings,
)
from core.orchestrator.postgres import PostgresCredentialConnectionFactory


_ALLOWED_OPERATIONS = frozenset({
    "orchestration",
    "orchestration.migrations",
    "task.create",
    "task.read",
    "task.transition",
    "task.retry.schedule",
    "task.event.append",
    "task.events",
    "task.analysis.propose",
    "task.analysis.approve",
    "task.approval.request",
    "task.approve",
    "task.reject",
    "task.authorization.fail",
    "task.authorization.revoke",
    "attempt.create",
    "attempt.prepare",
    "attempt.update",
    "attempt.list",
    "worker.claim",
    "worker.claim.authorized",
    "worker.peek",
    "worker.heartbeat",
    "worker.release",
    "worker.recovery",
    "worker.recovery.peek",
    "task.control.request",
    "task.control.poll",
    "task.control.acknowledge",
    "task.resume",
    "execution_artifact.list",
    "execution_artifact.read",
    "execution_artifact.save",
    "execution_result.read",
    "execution_result.save",
    "native_session_affinity.reserve",
    "native_session_affinity.record",
    "native_session_affinity.finish",
    "native_session_affinity.get",
    "supervisor.terminal_ack",
    "supervisor.output_persist",
    "supervisor.output_recover",
    "supervisor.live_reconnect",
    "control.operation.create",
    "control.operation.create_running",
    "control.operation.read",
    "control.operation.reconnect",
    "control.operations.list",
    "control.operation.exclusive_lock",
    "control.operation.transition",
    "control.event.append",
    "control.events.read",
})

_REQUESTER_ID = "frankenstein-local"
_PROJECT_ID = "frankenstein-system"
_TASK_ID = "frankenstein-orchestration"
_HARNESS_ID = "frankenstein"


def create_local_database_runtime(
    *,
    config_root: str | Path | None = None,
    connect_function=None,
) -> DatabaseRuntime:
    """Build a lazy PostgreSQL runtime using explicit system authorization.

    No database connection or migration is performed here.
    Credential values are retrieved only when a connection is requested.
    """
    root = (
        Path(config_root).expanduser().resolve()
        if config_root is not None
        else Path(__file__).resolve().parents[2] / "config"
    )

    settings = load_database_settings(
        root / "orchestration-database.json"
    )
    references = load_credential_references(
        root / "credential-references.json"
    )
    policies = load_credential_policies(
        root / "credential-authorization-policy.json"
    )

    scope_resolver = CredentialScopeResolver(
        user_registry=references,
    )
    provider_registry = CredentialProviderRegistry(
        providers=(OSCredentialStoreProvider(),),
    )
    authorizer = CredentialAuthorizer(**policies)

    resolver = CredentialResolver(
        scope_resolver=scope_resolver,
        authorizer=authorizer,
        provider_registry=provider_registry,
    )

    def request_factory(database_settings, purpose):
        if purpose not in _ALLOWED_OPERATIONS:
            raise ValueError("Unsupported database operation.")

        return CredentialAuthorizationRequest(
            credential_id=database_settings.connection_profile,
            execution_id=str(uuid4()),
            role="system",
            harness=_HARNESS_ID,
            operation=purpose,
            requester_id=_REQUESTER_ID,
            requester_kind="system",
            project_id=_PROJECT_ID,
            task_id=_TASK_ID,
        )

    connection_factory = PostgresCredentialConnectionFactory(
        credential_resolver=resolver,
        request_factory=request_factory,
        allowed_scopes=("user-global",),
        connect_function=connect_function,
    )

    return DatabaseRuntime(
        settings=settings,
        connection_factory=connection_factory,
    )
