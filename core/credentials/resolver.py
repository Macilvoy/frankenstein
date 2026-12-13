"""Coordinated, authorization-first credential resolution."""

from contextlib import nullcontext
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from types import MappingProxyType

from .authorization import (
    CredentialAuthorizationDecision,
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)
from .providers import CredentialValue, TransientCredentialProviderError
from .references import CredentialReference
from .scope import (
    CredentialProviderRegistry,
    CredentialScopeResolver,
)
from .state import CredentialIdentity, CredentialLifecycleStorage
from .leases import CredentialLease, CredentialLeaseError, CredentialLeaseRegistry


class CredentialResolutionError(RuntimeError):
    """Safe error raised when credential resolution cannot complete."""


@dataclass(frozen=True, slots=True)
class CredentialResolver:
    """Coordinate authorization, scoped lookup and provider dispatch."""

    scope_resolver: CredentialScopeResolver
    authorizer: CredentialAuthorizer
    provider_registry: CredentialProviderRegistry
    clock: Callable[[], datetime] = field(
        default=lambda: datetime.now(timezone.utc),
        compare=False,
        repr=False,
    )
    lifecycle_storages: Mapping[str, CredentialLifecycleStorage] = field(
        default_factory=dict,
        compare=False,
        repr=False,
    )
    lease_registry: CredentialLeaseRegistry | None = field(
        default=None,
        compare=False,
        repr=False,
    )
    retry_attempts: int = 3
    retry_backoff_seconds: float = 0.05
    retry_sleep: Callable[[float], None] = field(
        default=time.sleep,
        compare=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        if not isinstance(self.scope_resolver, CredentialScopeResolver):
            raise CredentialResolutionError("Invalid credential scope resolver.")
        if not isinstance(self.authorizer, CredentialAuthorizer):
            raise CredentialResolutionError("Invalid credential authorizer.")
        if not isinstance(self.provider_registry, CredentialProviderRegistry):
            raise CredentialResolutionError("Invalid credential provider registry.")
        if not callable(self.clock):
            raise CredentialResolutionError("Invalid credential clock.")
        if (
            isinstance(self.retry_attempts, bool)
            or not isinstance(self.retry_attempts, int)
            or not 1 <= self.retry_attempts <= 5
        ):
            raise CredentialResolutionError("Invalid credential retry attempt limit.")
        if (
            isinstance(self.retry_backoff_seconds, bool)
            or not isinstance(self.retry_backoff_seconds, (int, float))
            or not math.isfinite(self.retry_backoff_seconds)
            or not 0 <= self.retry_backoff_seconds <= 2
        ):
            raise CredentialResolutionError("Invalid credential retry delay.")
        if not callable(self.retry_sleep):
            raise CredentialResolutionError("Invalid credential retry sleep function.")
        try:
            storages = dict(self.lifecycle_storages)
        except Exception:
            raise CredentialResolutionError(
                "Invalid credential lifecycle storage mapping."
            ) from None
        for scope_name, storage in storages.items():
            if (
                scope_name not in {"user-global", "project"}
                or not isinstance(storage, CredentialLifecycleStorage)
                or storage.permitted_scope != scope_name
            ):
                raise CredentialResolutionError(
                    "Invalid credential lifecycle storage mapping."
                )
        object.__setattr__(self, "lifecycle_storages", MappingProxyType(storages))
        if self.lease_registry is not None and not isinstance(
            self.lease_registry, CredentialLeaseRegistry
        ):
            raise CredentialResolutionError("Invalid credential lease registry.")

    def resolve(
        self,
        request: CredentialAuthorizationRequest,
        *,
        allowed_scopes: tuple[str, ...],
        task_registry: Any = None,
        session_registry: Any = None,
        lease: CredentialLease | None = None,
    ) -> CredentialValue:
        """Authorize first, then resolve one protected credential value."""

        if not isinstance(request, CredentialAuthorizationRequest):
            raise CredentialResolutionError("Invalid credential resolution request.")

        if lease is not None:
            if not isinstance(lease, CredentialLease):
                raise CredentialResolutionError("Invalid credential lease.")
            if (
                lease.execution_id != request.execution_id
                or lease.harness_id != request.harness
                or request.credential_id not in lease.allowed_credential_ids
            ):
                raise CredentialResolutionError(
                    "Credential lease does not match the request."
                )
            if self.lease_registry is None:
                raise CredentialResolutionError(
                    "Credential lease registry is unavailable."
                )

        # Authorization is deliberately performed before reference lookup.
        try:
            decision = self.authorizer.authorize(request)
        except Exception:
            raise CredentialResolutionError(
                "Credential authorization could not be completed."
            ) from None

        if not isinstance(decision, CredentialAuthorizationDecision):
            raise CredentialResolutionError(
                "Credential authorization returned an invalid decision."
            )
        if decision.authorized is not True:
            raise CredentialResolutionError("Credential access denied.")

        # Scope permissions are supplied by trusted orchestration context.
        try:
            reference = self.scope_resolver.resolve(
                request.credential_id,
                allowed_scopes=allowed_scopes,
                project_id=request.project_id,
                task_registry=task_registry,
                session_registry=session_registry,
            )
        except Exception:
            raise CredentialResolutionError(
                "Credential reference could not be resolved."
            ) from None

        if not isinstance(reference, CredentialReference):
            raise CredentialResolutionError(
                "Credential scope resolver returned an invalid reference."
            )
        if reference.id != request.credential_id:
            raise CredentialResolutionError(
                "Resolved credential identity does not match the request."
            )

        # Expiration is checked only after authorization and scoped lookup,
        # and before provider discovery or access.
        metadata = reference.metadata or {}
        expires_at = metadata.get("expires_at")
        if expires_at is not None:
            try:
                if not isinstance(expires_at, str) or not expires_at:
                    raise ValueError("Invalid expiration timestamp.")
                normalized = expires_at[:-1] + "+00:00" if expires_at.endswith("Z") else expires_at
                expiration = datetime.fromisoformat(normalized)
                if expiration.tzinfo is None or expiration.utcoffset() is None:
                    raise ValueError("Expiration timestamp must include a timezone.")
                now = self.clock()
                if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
                    raise ValueError("Clock must return a timezone-aware datetime.")
                if now.astimezone(timezone.utc) >= expiration.astimezone(timezone.utc):
                    raise CredentialResolutionError("Credential reference has expired.")
            except CredentialResolutionError:
                raise
            except Exception:
                raise CredentialResolutionError(
                    "Credential expiration could not be validated."
                ) from None

        # Lock order matches lifecycle-manager operations:
        # cross-process transaction first, then the in-process lease registry.
        lifecycle_storage = self.lifecycle_storages.get(reference.scope)
        transaction = (
            lifecycle_storage.transaction()
            if lifecycle_storage is not None
            else nullcontext()
        )
        lease_lock = (
            self.lease_registry.synchronized()
            if lease is not None and self.lease_registry is not None
            else nullcontext()
        )
        with transaction, lease_lock:
            return self._resolve_value(reference, request, lease)

    def _resolve_value(
        self,
        reference: CredentialReference,
        request: CredentialAuthorizationRequest,
        lease: CredentialLease | None,
    ) -> CredentialValue:
        """Resolve and optionally register a value in its execution lease."""
        # Persistent lifecycle enforcement is opt-in for compatibility.
        if self.lifecycle_storages:
            storage = self.lifecycle_storages.get(reference.scope)
            if storage is None:
                raise CredentialResolutionError(
                    "Credential lifecycle state is not configured for this scope."
                )

            if reference.scope == "user-global":
                owner_id = None
            elif reference.scope == "project":
                owner_id = request.project_id
                if owner_id != storage.owner_id:
                    raise CredentialResolutionError(
                        "Credential lifecycle project identity mismatch."
                    )
            else:
                raise CredentialResolutionError(
                    "Persistent lifecycle enforcement does not support this scope."
                )

            try:
                identity = CredentialIdentity(
                    scope=reference.scope,
                    credential_id=reference.id,
                    owner_id=owner_id,
                )
                record = storage.get(identity)
            except Exception:
                raise CredentialResolutionError(
                    "Credential lifecycle state could not be validated."
                ) from None

            if record is None or record.status != "active":
                raise CredentialResolutionError("Credential is not active.")

            lifecycle_guard = (storage, identity, record.revision)

            # Lifecycle-managed values must be held by an execution-bound
            # lease so revocation can invalidate them and synchronize access.
            if lease is None or self.lease_registry is None:
                raise CredentialResolutionError(
                    "Lifecycle-managed credentials require an execution lease."
                )

        # Exact provider dispatch; no fallback to another provider.
        try:
            provider = self.provider_registry.get(reference.provider)
        except Exception:
            raise CredentialResolutionError(
                "Required credential provider is unavailable."
            ) from None

        value = None
        for attempt in range(self.retry_attempts):
            try:
                value = provider.resolve(reference)
                break
            except TransientCredentialProviderError:
                if attempt + 1 >= self.retry_attempts:
                    raise CredentialResolutionError(
                        "Credential provider resolution failed after transient retries."
                    ) from None
                try:
                    self.retry_sleep(
                        self.retry_backoff_seconds * (attempt + 1)
                    )
                except Exception:
                    raise CredentialResolutionError(
                        "Credential provider retry could not be scheduled."
                    ) from None
            except Exception:
                raise CredentialResolutionError(
                    "Credential provider resolution failed."
                ) from None

        if not isinstance(value, CredentialValue):
            raise CredentialResolutionError(
                "Credential provider returned an invalid value."
            )

        if lease is not None:
            try:
                if reference.scope == "user-global":
                    owner_id = None
                elif reference.scope == "project":
                    owner_id = request.project_id
                else:
                    raise CredentialLeaseError(
                        "Unsupported persistent lease scope."
                    )
                identity = CredentialIdentity(
                    scope=reference.scope,
                    credential_id=reference.id,
                    owner_id=owner_id,
                )
                lease.store(
                    reference.id,
                    value,
                    execution_id=request.execution_id,
                    harness_id=request.harness,
                )
                if self.lifecycle_storages:
                    guard = locals().get("lifecycle_guard")
                    if guard is None:
                        raise CredentialLeaseError(
                            "Lifecycle revision guard is unavailable."
                        )
                    lease.bind_lifecycle_guard(
                        reference.id,
                        guard[0],
                        guard[1],
                        guard[2],
                    )
                self.lease_registry.register(identity, lease, reference.id)
            except Exception:
                lease.invalidate(reference.id)
                raise CredentialResolutionError(
                    "Credential could not be registered in its lease."
                ) from None

        return value
