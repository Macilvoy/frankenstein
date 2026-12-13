
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone

from .audit_storage import CredentialAuditStorage
from .authorization import (
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)
from .leases import CredentialLeaseRegistry
from .references import CredentialReference
from .scope import CredentialProviderRegistry
from .state import (
    CredentialIdentity,
    CredentialLifecycleStorage,
)


class CredentialLifecycleManagerError(RuntimeError):
    pass


class CredentialLifecycleManager:
    """Authorized lifecycle operations for one persistent credential scope."""

    def __init__(
        self,
        *,
        storage: CredentialLifecycleStorage,
        authorizer: CredentialAuthorizer,
        provider_registry: CredentialProviderRegistry,
        lease_registry: CredentialLeaseRegistry,
        audit_storage: CredentialAuditStorage,
        clock=None,
    ):
        if not isinstance(storage, CredentialLifecycleStorage):
            raise CredentialLifecycleManagerError("Invalid lifecycle storage.")
        if not isinstance(audit_storage, CredentialAuditStorage):
            raise CredentialLifecycleManagerError("Invalid audit storage.")
        if (audit_storage.scope != storage.permitted_scope
                or audit_storage.owner_id != storage.owner_id):
            raise CredentialLifecycleManagerError(
                "Audit storage scope does not match lifecycle storage."
            )
        if not isinstance(authorizer, CredentialAuthorizer):
            raise CredentialLifecycleManagerError("Invalid authorizer.")
        if not isinstance(provider_registry, CredentialProviderRegistry):
            raise CredentialLifecycleManagerError("Invalid provider registry.")
        if not isinstance(lease_registry, CredentialLeaseRegistry):
            raise CredentialLifecycleManagerError("Invalid lease registry.")
        if clock is not None and not callable(clock):
            raise CredentialLifecycleManagerError("Invalid clock.")

        self.storage = storage
        self.audit_storage = audit_storage
        self.authorizer = authorizer
        self.provider_registry = provider_registry
        self.lease_registry = lease_registry
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _identity(self, reference, request):
        if not isinstance(reference, CredentialReference):
            raise CredentialLifecycleManagerError("Invalid credential reference.")
        if not isinstance(request, CredentialAuthorizationRequest):
            raise CredentialLifecycleManagerError("Invalid authorization request.")
        if request.credential_id != reference.id:
            raise CredentialLifecycleManagerError("Credential identity mismatch.")
        if reference.scope != self.storage.permitted_scope:
            raise CredentialLifecycleManagerError("Credential scope mismatch.")

        if reference.scope == "user-global":
            owner_id = None
        elif reference.scope == "project":
            owner_id = request.project_id
            if owner_id != self.storage.owner_id:
                raise CredentialLifecycleManagerError("Project identity mismatch.")
        else:
            raise CredentialLifecycleManagerError(
                "Only persistent user-global and project scopes are supported."
            )

        return CredentialIdentity(
            scope=reference.scope,
            credential_id=reference.id,
            owner_id=owner_id,
        )

    def _audit_event(self, request, identity, event_type, outcome, reason_code):
        try:
            actor_type = request.requester_kind
            if actor_type not in {"human", "system", "agent", "harness"}:
                raise ValueError("Invalid audit actor.")
            self.audit_storage.append(
                event_type=event_type,
                credential_id=identity.credential_id,
                actor_type=actor_type,
                actor_id=request.requester_id,
                execution_id=request.execution_id,
                harness_id=request.harness,
                outcome=outcome,
                reason_code=reason_code,
            )
        except Exception:
            raise CredentialLifecycleManagerError(
                "Credential audit write failed."
            ) from None

    def _audit_denial(self, request, identity, operation):
        try:
            self._audit_event(
                request, identity, "credential.authorization",
                "denied", operation,
            )
        except Exception:
            pass

    def _authorize(self, request, operation, identity):
        if request.operation != operation:
            self._audit_denial(request, identity, operation)
            raise CredentialLifecycleManagerError("Operation mismatch.")

        try:
            decision = self.authorizer.authorize(request)
        except Exception:
            self._audit_denial(request, identity, operation)
            raise CredentialLifecycleManagerError(
                "Credential authorization failed."
            ) from None

        if decision.authorized is not True:
            self._audit_denial(request, identity, operation)
            raise CredentialLifecycleManagerError("Credential operation denied.")

        # This durable record is the audit barrier: no mutation follows
        # unless the authorization event has been persisted successfully.
        self._audit_event(
            request, identity, "credential.authorization",
            "success", operation,
        )
        self._audit_event(
            request, identity, "credential.operation_started",
            "started", operation,
        )

    @contextmanager
    def _audit_result(self, request, identity, event_type, reason_code):
        try:
            yield
        except Exception:
            # The started event remains as a durable record even if this
            # best-effort terminal failure event cannot be persisted.
            try:
                self._audit_event(
                    request, identity, event_type, "failure", reason_code
                )
            except Exception:
                pass
            raise

    def _provider(self, reference):
        try:
            return self.provider_registry.get(reference.provider)
        except Exception:
            raise CredentialLifecycleManagerError(
                "Credential provider unavailable."
            ) from None

    def _record(self, identity):
        try:
            return self.storage.get(identity)
        except Exception:
            raise CredentialLifecycleManagerError(
                "Credential lifecycle state unavailable."
            ) from None

    def initialize(self, reference, request):
        identity = self._identity(reference, request)
        self._authorize(request, "initialize", identity)
        with self._audit_result(
            request, identity, "credential.initialized", "initialized"
        ):
            with self.storage.transaction(), self.lease_registry.synchronized():
                provider = self._provider(reference)
    
                try:
                    provider.resolve(reference)
                    record = self.storage.update(
                        identity, status="active", operation="created"
                    )
                    self._audit_event(
                        request, identity, "credential.initialized",
                        "success", "initialized",
                    )
                    return record
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Credential initialization failed."
                    ) from None

    def revoke(self, reference, request):
        identity = self._identity(reference, request)
        self._authorize(request, "revoke", identity)
        with self._audit_result(
            request, identity, "credential.revoked", "revoked"
        ):
            with self.storage.transaction(), self.lease_registry.synchronized():
    
                if self._record(identity) is None:
                    raise CredentialLifecycleManagerError("Lifecycle record not found.")
    
                try:
                    record = self.storage.update(
                        identity, status="revoked", operation="revoked"
                    )
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Credential revocation failed."
                    ) from None
    
                try:
                    self.lease_registry.invalidate(identity)
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Credential revoked; lease invalidation requires recovery."
                    ) from None
    
                self._audit_event(
                    request, identity, "credential.revoked",
                    "success", "revoked",
                )
                return record

    def rotate(self, reference, replacement_value, request):
        identity = self._identity(reference, request)
        self._authorize(request, "rotate", identity)
        with self._audit_result(
            request, identity, "credential.rotated", "rotated"
        ):
            with self.storage.transaction(), self.lease_registry.synchronized():
    
                if not isinstance(replacement_value, str) or not replacement_value:
                    raise CredentialLifecycleManagerError("Invalid replacement value.")
    
                current = self._record(identity)
                if current is None or current.status != "active":
                    raise CredentialLifecycleManagerError(
                        "Only an active credential can be rotated."
                    )
    
                provider = self._provider(reference)
                if (
                    getattr(provider, "provider_id", None) != reference.provider
                    or not callable(getattr(provider, "set", None))
                ):
                    raise CredentialLifecycleManagerError(
                        "Provider does not support credential updates."
                    )
    
                try:
                    self.storage.update(
                        identity, status="revoked", operation="revoked"
                    )
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Could not establish rotation revocation barrier."
                    ) from None
    
                try:
                    self.lease_registry.invalidate(identity)
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Credential revoked; lease invalidation requires recovery."
                    ) from None
    
                try:
                    provider.set(reference, replacement_value)
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Provider update failed; credential remains revoked."
                    ) from None
    
                try:
                    now = self.clock()
                    if not isinstance(now, datetime) or now.tzinfo is None:
                        raise ValueError("Invalid clock result.")
                    rotated_at = now.astimezone(timezone.utc).isoformat().replace(
                        "+00:00", "Z"
                    )
                    record = self.storage.update(
                        identity,
                        status="active",
                        operation="rotated",
                        rotated_at=rotated_at,
                    )
                    self._audit_event(
                        request, identity, "credential.rotated",
                        "success", "rotated",
                    )
                    return record
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Provider updated, but lifecycle activation failed; credential remains revoked."
                    ) from None

    def restore(self, reference, request):
        identity = self._identity(reference, request)
        self._authorize(request, "restore", identity)
        with self._audit_result(
            request, identity, "credential.restored", "restored"
        ):
            with self.storage.transaction(), self.lease_registry.synchronized():
    
                current = self._record(identity)
                if current is None or current.status != "revoked":
                    raise CredentialLifecycleManagerError(
                        "Only a revoked credential can be restored."
                    )
    
                provider = self._provider(reference)
                try:
                    provider.resolve(reference)
                    record = self.storage.update(
                        identity, status="active", operation="restored"
                    )
                    self._audit_event(
                        request, identity, "credential.restored",
                        "success", "restored",
                    )
                    return record
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Restoration failed; credential remains revoked."
                    ) from None

    def delete_provider_entry(self, reference, request):
        identity = self._identity(reference, request)
        self._authorize(request, "delete_provider_entry", identity)
        with self._audit_result(
            request, identity, "credential.provider_entry_deleted", "provider_entry_deleted"
        ):
            with self.storage.transaction(), self.lease_registry.synchronized():
    
                current = self._record(identity)
                if current is None:
                    raise CredentialLifecycleManagerError("Lifecycle record not found.")
    
                provider = self._provider(reference)
                if (
                    getattr(provider, "provider_id", None) != reference.provider
                    or not callable(getattr(provider, "delete", None))
                ):
                    raise CredentialLifecycleManagerError(
                        "Provider does not support entry deletion."
                    )
    
                if current.status == "active":
                    try:
                        self.storage.update(
                            identity, status="revoked", operation="revoked"
                        )
                    except Exception:
                        raise CredentialLifecycleManagerError(
                            "Could not establish deletion revocation barrier."
                        ) from None
    
                try:
                    self.lease_registry.invalidate(identity)
                    provider.delete(reference)
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Provider deletion failed; credential remains revoked."
                    ) from None
    
                self._audit_event(
                    request, identity, "credential.provider_entry_deleted",
                    "success", "provider_entry_deleted",
                )
                return True

    def delete_reference_state(self, reference, request):
        identity = self._identity(reference, request)
        self._authorize(request, "delete_reference_state", identity)
        with self._audit_result(
            request, identity, "credential.reference_state_deleted", "reference_state_deleted"
        ):

            with self.storage.transaction(), self.lease_registry.synchronized():
                current = self._record(identity)
                if current is None or current.status != "revoked":
                    raise CredentialLifecycleManagerError(
                        "Only revoked lifecycle metadata can be deleted."
                    )

                try:
                    deleted = self.storage.delete_reference_state(identity)
                    self._audit_event(
                        request, identity, "credential.reference_state_deleted",
                        "success", "reference_state_deleted",
                    )
                    return deleted
                except Exception:
                    raise CredentialLifecycleManagerError(
                        "Lifecycle metadata deletion failed."
                    ) from None
