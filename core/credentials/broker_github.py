"""Trusted, fixed-purpose GitHub repository metadata broker operation.

This module is an internal handler only. It is not registered as a harness tool
and must only be called by a trusted orchestrator-side broker.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.broker_context import BrokerExecutionContext
from core.credentials.authorization import CredentialAuthorizationRequest
from core.credentials.leases import CredentialLease
from core.credentials.providers import CredentialValue
from core.credentials.redaction import SecretRedactor
from core.credentials.resolver import CredentialResolutionError, CredentialResolver


_OPERATION = "github.repository.read_metadata.v1"
_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
_CREDENTIAL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_MAX_RESPONSE = 64 * 1024
_TIMEOUT_SECONDS = 5.0
_API_VERSION = "2022-11-28"


class BrokerOperationError(RuntimeError):
    """Stable, non-sensitive broker operation failure."""


@dataclass(frozen=True, slots=True)
class GitHubRepositoryRegistration:
    project_id: str
    owner: str
    repository: str
    credential_id: str

    def __post_init__(self):
        if (
            not isinstance(self.project_id, str)
            or not self.project_id.strip()
            or len(self.project_id) > 256
            or any(ord(ch) < 32 for ch in self.project_id)
        ):
            raise ValueError("Invalid trusted project binding.")
        if not isinstance(self.owner, str) or not _OWNER_RE.fullmatch(self.owner):
            raise ValueError("Invalid trusted repository owner.")
        if (
            not isinstance(self.repository, str)
            or not _REPO_RE.fullmatch(self.repository)
            or self.repository in {".", ".."}
        ):
            raise ValueError("Invalid trusted repository name.")
        if (
            not isinstance(self.credential_id, str)
            or not _CREDENTIAL_RE.fullmatch(self.credential_id)
        ):
            raise ValueError("Invalid trusted credential reference.")
        object.__setattr__(self, "owner", self.owner.lower())
        object.__setattr__(self, "repository", self.repository.lower())




def _validate_project_operation_binding(
    operation: object,
    project_id: str | None = None,
) -> bool:
    """Check that a handler's credential graph is complete and project-isolated."""
    if not isinstance(operation, GitHubRepositoryMetadataOperation):
        return False
    registration = getattr(operation, "registration", None)
    resolver = getattr(operation, "resolver", None)
    audit_storage = getattr(operation, "audit_storage", None)
    if (
        not isinstance(registration, GitHubRepositoryRegistration)
        or (project_id is not None and registration.project_id != project_id)
        or not isinstance(resolver, CredentialResolver)
        or resolver.lease_registry is None
        or not isinstance(audit_storage, CredentialAuditStorage)
        or audit_storage.scope != "project"
        or audit_storage.owner_id != registration.project_id
    ):
        return False

    # The four policy layers are independent mandatory gates. An absent layer
    # is a deny-all policy in normal resolution, but is a deployment error here.
    policies = getattr(resolver.authorizer, "_policies", None)
    if not isinstance(policies, Mapping) or set(policies) != {"user", "project", "task", "harness"}:
        return False
    if any(not callable(getattr(policy, "authorize", None)) for policy in policies.values()):
        return False

    # The exact credential must exist only in this project's registry and
    # resolve through an explicitly registered provider.
    scope_resolver = resolver.scope_resolver
    project_registries = getattr(scope_resolver, "_project_registries", None)
    if not isinstance(project_registries, Mapping):
        return False
    project_registry = project_registries.get(registration.project_id)
    if project_registry is None:
        return False
    try:
        reference = project_registry.get(registration.credential_id)
        if reference.scope != "project":
            return False
        resolver.provider_registry.get(reference.provider)
    except Exception:
        return False

    # Require persistent project lifecycle state, so revocation can invalidate
    # execution leases rather than relying on process-local lifetime alone.
    lifecycle = resolver.lifecycle_storages.get("project")
    if (
        lifecycle is None
        or lifecycle.permitted_scope != "project"
        or lifecycle.owner_id != registration.project_id
    ):
        return False
    return True


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _default_http_get(url: str, headers: Mapping[str, str], timeout: float):
    opener = urllib.request.build_opener(_NoRedirect)
    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, response.headers, response.read(_MAX_RESPONSE + 1)
    except urllib.error.HTTPError as exc:
        # HTTPError is also a response; return only status/headers/body to the
        # strict validator. Never propagate its text or body in exceptions.
        try:
            return exc.code, exc.headers, exc.read(_MAX_RESPONSE + 1)
        finally:
            exc.close()


def _reject_duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field.")
        result[key] = value
    return result


def _safe_result(payload: object, *, owner: str, repository: str) -> dict:
    if not isinstance(payload, dict):
        raise BrokerOperationError("invalid_provider_response")
    expected_full_name = f"{owner}/{repository}"
    full_name = payload.get("full_name")
    if not isinstance(full_name, str) or full_name.lower() != expected_full_name:
        raise BrokerOperationError("repository_identity_mismatch")
    repository_id = payload.get("id")
    if isinstance(repository_id, bool) or not isinstance(repository_id, int) or repository_id <= 0:
        raise BrokerOperationError("invalid_provider_response")
    private = payload.get("private")
    archived = payload.get("archived")
    default_branch = payload.get("default_branch")
    visibility = payload.get("visibility")
    if not isinstance(private, bool) or not isinstance(archived, bool):
        raise BrokerOperationError("invalid_provider_response")
    if (
        not isinstance(default_branch, str)
        or not default_branch
        or len(default_branch) > 255
        or any(ord(ch) < 32 for ch in default_branch)
    ):
        raise BrokerOperationError("invalid_provider_response")
    if visibility not in {"public", "private", "internal"}:
        raise BrokerOperationError("invalid_provider_response")
    return {
        "repository_id": repository_id,
        "full_name": expected_full_name,
        "private": private,
        "default_branch": default_branch,
        "archived": archived,
        "visibility": visibility,
    }


class GitHubRepositoryMetadataOperation:
    """Execute one configured GET without exposing its credential to a harness."""

    def __init__(
        self,
        *,
        registration: GitHubRepositoryRegistration,
        resolver: CredentialResolver,
        audit_storage: CredentialAuditStorage,
        http_get=None,
        timeout: float = _TIMEOUT_SECONDS,
        max_response_bytes: int = _MAX_RESPONSE,
    ):
        if not isinstance(registration, GitHubRepositoryRegistration):
            raise ValueError("Invalid trusted operation registration.")
        if not isinstance(resolver, CredentialResolver) or resolver.lease_registry is None:
            raise ValueError("Trusted credential resolver requires a lease registry.")
        if not isinstance(audit_storage, CredentialAuditStorage):
            raise ValueError("Invalid trusted audit storage.")
        if audit_storage.scope != "project" or audit_storage.owner_id != registration.project_id:
            raise ValueError("Audit storage must match the trusted project.")
        if (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or timeout <= 0 or timeout > 15
        ):
            raise ValueError("Invalid operation timeout.")
        if (
            isinstance(max_response_bytes, bool)
            or not isinstance(max_response_bytes, int)
            or not 1024 <= max_response_bytes <= _MAX_RESPONSE
        ):
            raise ValueError("Invalid response size limit.")
        self.registration = registration
        self.resolver = resolver
        self.audit_storage = audit_storage
        self.http_get = http_get or _default_http_get
        self.timeout = float(timeout)
        self.max_response_bytes = max_response_bytes

    def _audit(self, context, outcome: str):
        self.audit_storage.append(
            event_type="credential.broker_operation",
            credential_id=self.registration.credential_id,
            actor_type=context.requester_kind,
            actor_id=context.requester_id,
            owner_id=self.registration.project_id,
            execution_id=context.execution_id,
            harness_id=context.harness,
            outcome=outcome,
            reason_code=_OPERATION,
        )

    def execute(self, arguments: Mapping[str, object], *, context: BrokerExecutionContext) -> Mapping[str, object]:
        if not isinstance(context, BrokerExecutionContext):
            raise BrokerOperationError("invalid_execution_context")
        if context.project_id != self.registration.project_id:
            raise BrokerOperationError("project_binding_mismatch")
        if not isinstance(arguments, Mapping) or dict(arguments):
            raise BrokerOperationError("invalid_arguments")

        try:
            # Durable start record is a barrier before credential resolution or
            # network access. Audit failure prevents the operation entirely.
            self._audit(context, "started")
        except Exception:
            raise BrokerOperationError("audit_unavailable") from None

        lease = CredentialLease(
            execution_id=context.execution_id,
            harness_id=context.harness,
            credentials={},
            allowed_credential_ids=frozenset({self.registration.credential_id}),
        )
        try:
            request = CredentialAuthorizationRequest(
                credential_id=self.registration.credential_id,
                execution_id=context.execution_id,
                role=context.role,
                harness=context.harness,
                operation=_OPERATION,
                requester_id=context.requester_id,
                requester_kind=context.requester_kind,
                project_id=context.project_id,
                task_id=context.task_id,
            )
            credential = self.resolver.resolve(
                request,
                allowed_scopes=("project",),
                lease=lease,
            )
            if not isinstance(credential, CredentialValue):
                raise BrokerOperationError("credential_unavailable")
            url = (
                "https://api.github.com/repos/"
                f"{self.registration.owner}/{self.registration.repository}"
            )
            headers = {
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {credential.reveal()}",
                "X-GitHub-Api-Version": _API_VERSION,
                "User-Agent": "Frankenstein-Orchestrator",
            }
            try:
                status, response_headers, raw = self.http_get(
                    url, MappingProxyType(headers), self.timeout
                )
            except Exception:
                raise BrokerOperationError("provider_unavailable") from None
            finally:
                headers.pop("Authorization", None)

            if status != 200:
                raise BrokerOperationError("provider_rejected_request")
            content_type = ""
            try:
                content_type = response_headers.get("Content-Type", "")
            except Exception:
                pass
            if not isinstance(content_type, str) or content_type.split(";", 1)[0].strip().lower() != "application/json":
                raise BrokerOperationError("invalid_provider_response")
            if not isinstance(raw, bytes) or len(raw) > self.max_response_bytes:
                raise BrokerOperationError("provider_response_too_large")
            try:
                decoded = raw.decode("utf-8", errors="strict")
                payload = json.loads(
                    decoded,
                    object_pairs_hook=_reject_duplicate_keys,
                    parse_constant=lambda _value: (_ for _ in ()).throw(ValueError()),
                )
            except Exception:
                raise BrokerOperationError("invalid_provider_response") from None

            result = _safe_result(
                payload,
                owner=self.registration.owner,
                repository=self.registration.repository,
            )
            redactor = SecretRedactor()
            redactor.register(credential)
            try:
                protected = redactor.redact_structured(result)
            finally:
                redactor.abort()
            if protected != result:
                raise BrokerOperationError("sensitive_result_rejected")
            self._audit(context, "success")
            return MappingProxyType(protected)
        except BrokerOperationError as exc:
            try:
                self._audit(context, "failure")
            except Exception:
                raise BrokerOperationError("audit_unavailable") from None
            raise exc
        except CredentialResolutionError:
            try:
                self._audit(context, "denied")
            except Exception:
                raise BrokerOperationError("audit_unavailable") from None
            raise BrokerOperationError("credential_denied") from None
        except Exception:
            try:
                self._audit(context, "failure")
            except Exception:
                raise BrokerOperationError("audit_unavailable") from None
            raise BrokerOperationError("operation_failed") from None
        finally:
            lease.close()



def create_github_repository_metadata_invocation_service(
    *,
    repository,
    operation: GitHubRepositoryMetadataOperation,
    requester_id: str,
    requester_kind: str = "system",
):
    """Compose the fixed GitHub metadata handler into a trusted broker service.

    The operation (including its project/repository/credential binding,
    credential resolver, authorization policy, and audit storage) must already
    have been constructed by trusted deployment composition. The returned
    service still obtains task, attempt, execution, project, role, and harness
    identity from the persisted repository snapshot on every invocation.
    """
    if not _validate_project_operation_binding(operation):
        raise TypeError(
            "A trusted GitHub repository metadata operation must be a fully authorized, fully initialized project-bound lifecycle-managed operation."
        )

    from core.credentials.broker_dispatch import BrokerOperationRegistration
    from core.credentials.broker_service import create_broker_invocation_service

    return create_broker_invocation_service(
        repository=repository,
        registrations=(BrokerOperationRegistration(
            operation_id=_OPERATION,
            handler=operation,
        ),),
        requester_id=requester_id,
        requester_kind=requester_kind,
    )



def create_github_repository_metadata_invocation_service_factory(
    *,
    repository,
    operation_resolver,
    requester_id: str,
    requester_kind: str = "system",
):
    """Build the supervisor callback from a trusted task-scoped operation resolver.

    The resolver is deployment-owned and must select an operation using only
    authoritative persisted task/attempt state. Its result is type-checked
    before the fixed one-operation service is composed. The supervisor passes
    selectors here; the resulting service independently reloads execution
    identity when the harness makes a request.
    """
    if not callable(operation_resolver):
        raise TypeError("A trusted GitHub operation resolver is required.")

    def create(task_id: str, attempt_id: str):
        if (
            not isinstance(task_id, str) or not task_id.strip()
            or not isinstance(attempt_id, str) or not attempt_id.strip()
        ):
            raise BrokerOperationError("invalid_execution_selector")
        try:
            operation = operation_resolver(task_id, attempt_id)
        except Exception:
            raise BrokerOperationError("operation_registration_unavailable") from None
        if not isinstance(operation, GitHubRepositoryMetadataOperation):
            raise BrokerOperationError("operation_not_registered")
        return create_github_repository_metadata_invocation_service(
            repository=repository,
            operation=operation,
            requester_id=requester_id,
            requester_kind=requester_kind,
        )

    return create



def create_project_bound_github_repository_metadata_invocation_service_factory(
    *,
    repository,
    operations_by_project: Mapping[str, GitHubRepositoryMetadataOperation],
    requester_id: str,
    requester_kind: str = "system",
):
    """Build a supervisor callback from an immutable project-operation allowlist.

    Project selection is read from the same authoritative task/attempt
    snapshot used by the broker context factory. No project, repository,
    credential, or operation selector is accepted from the harness.
    """
    from types import MappingProxyType
    from core.orchestrator.models import AttemptStatus, TaskStatus

    if not callable(getattr(repository, "get_broker_execution_snapshot", None)):
        raise TypeError("A trusted task repository is required.")
    if not isinstance(operations_by_project, Mapping) or not operations_by_project:
        raise TypeError("At least one trusted project operation is required.")
    configured = dict(operations_by_project)
    for project_id, operation in configured.items():
        if (
            not isinstance(project_id, str)
            or not project_id.strip()
            or not _validate_project_operation_binding(operation, project_id)
        ):
            raise ValueError("Project operation allowlist contains an invalid binding.")
    frozen_operations = MappingProxyType(configured)

    def create(task_id: str, attempt_id: str):
        if (
            not isinstance(task_id, str) or not task_id.strip()
            or not isinstance(attempt_id, str) or not attempt_id.strip()
        ):
            raise BrokerOperationError("invalid_execution_selector")
        try:
            task, attempt = repository.get_broker_execution_snapshot(task_id, attempt_id)
        except Exception:
            raise BrokerOperationError("execution_state_unavailable") from None
        if task is None or str(getattr(task, "id", "")) != task_id:
            raise BrokerOperationError("task_not_found")
        if getattr(task, "status", None) != TaskStatus.EXECUTING:
            raise BrokerOperationError("task_not_executing")
        if str(getattr(task, "current_attempt_id", "")) != attempt_id:
            raise BrokerOperationError("attempt_not_current")
        if (
            attempt is None
            or str(getattr(attempt, "id", "")) != attempt_id
            or str(getattr(attempt, "task_id", "")) != task_id
            or getattr(attempt, "status", None) != AttemptStatus.RUNNING
        ):
            raise BrokerOperationError("attempt_not_active")
        metadata = getattr(attempt, "metadata", None)
        if not isinstance(metadata, dict) or metadata.get("dispatch_state") != "started":
            raise BrokerOperationError("dispatch_not_confirmed")
        project_id = getattr(getattr(task, "request", None), "project_id", None)
        if not isinstance(project_id, str) or not project_id.strip():
            raise BrokerOperationError("project_identity_unavailable")
        operation = frozen_operations.get(project_id)
        if operation is None:
            raise BrokerOperationError("project_operation_not_registered")
        return create_github_repository_metadata_invocation_service(
            repository=repository,
            operation=operation,
            requester_id=requester_id,
            requester_kind=requester_kind,
        )

    return create
