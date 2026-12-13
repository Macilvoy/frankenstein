"""Execution-scoped credential leases and lifecycle invalidation."""

from contextlib import contextmanager
from threading import RLock
from typing import Mapping
from weakref import ReferenceType, ref
from weakref import WeakSet

from .providers import CredentialValue
from .state import CredentialIdentity, CredentialLifecycleStorage


class CredentialLeaseError(RuntimeError):
    """Raised when credential lease access is invalid."""


class CredentialLease:
    """Holds credential references for one execution and harness."""

    __slots__ = (
        "_execution_id",
        "_harness_id",
        "_allowed_credential_ids",
        "_values",
        "_closed",
        "_lock",
        "_registry_links",
        "_lifecycle_guards",
        "__weakref__",
    )

    def __init__(
        self,
        *,
        execution_id: str,
        harness_id: str,
        credentials: Mapping[str, CredentialValue],
        allowed_credential_ids: frozenset[str],
    ) -> None:
        if not isinstance(execution_id, str) or not execution_id.strip():
            raise CredentialLeaseError("Invalid execution identity.")
        if not isinstance(harness_id, str) or not harness_id.strip():
            raise CredentialLeaseError("Invalid harness identity.")
        if not isinstance(credentials, Mapping):
            raise CredentialLeaseError("Invalid credential collection.")
        if isinstance(allowed_credential_ids, (str, bytes)):
            raise CredentialLeaseError("Credential permissions must be explicit.")

        try:
            allowed = tuple(allowed_credential_ids)
        except TypeError:
            raise CredentialLeaseError("Invalid credential permissions.") from None

        if any(not isinstance(item, str) or not item.strip() for item in allowed):
            raise CredentialLeaseError("Invalid credential permission.")
        if len(allowed) != len(set(allowed)):
            raise CredentialLeaseError("Duplicate credential permission.")

        values = dict(credentials)
        if any(not isinstance(key, str) or not key.strip() for key in values):
            raise CredentialLeaseError("Invalid credential identity.")
        if any(not isinstance(value, CredentialValue) for value in values.values()):
            raise CredentialLeaseError("Invalid credential value.")
        if not set(values).issubset(set(allowed)):
            raise CredentialLeaseError("Credential collection exceeds its allowlist.")

        self._execution_id = execution_id
        self._harness_id = harness_id
        self._allowed_credential_ids = frozenset(allowed)
        self._values = values
        self._closed = False
        self._lock = RLock()
        self._registry_links = set()
        self._lifecycle_guards = {}

    @property
    def execution_id(self) -> str:
        return self._execution_id

    @property
    def harness_id(self) -> str:
        return self._harness_id

    @property
    def allowed_credential_ids(self) -> frozenset[str]:
        return self._allowed_credential_ids

    @property
    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def get(
        self,
        credential_id: str,
        *,
        execution_id: str,
        harness_id: str,
    ) -> CredentialValue:
        # Read the guard reference first, then acquire locks in the global
        # order: lifecycle transaction lock -> lease lock.
        with self._lock:
            guard = self._lifecycle_guards.get(credential_id)

        if guard is None:
            with self._lock:
                if self._closed:
                    raise CredentialLeaseError("Credential lease is closed.")
                if execution_id != self._execution_id:
                    raise CredentialLeaseError("Execution identity mismatch.")
                if harness_id != self._harness_id:
                    raise CredentialLeaseError("Harness identity mismatch.")
                if credential_id not in self._allowed_credential_ids:
                    raise CredentialLeaseError("Credential access is not permitted.")
                value = self._values.get(credential_id)
                if value is None:
                    raise CredentialLeaseError(
                        "Credential is unavailable in this lease."
                    )
                return value

        storage, identity, expected_revision = guard
        stale = False
        links = ()

        try:
            with storage.transaction():
                record = storage.get(identity)
                with self._lock:
                    if self._closed:
                        raise CredentialLeaseError("Credential lease is closed.")
                    if execution_id != self._execution_id:
                        raise CredentialLeaseError("Execution identity mismatch.")
                    if harness_id != self._harness_id:
                        raise CredentialLeaseError("Harness identity mismatch.")
                    if credential_id not in self._allowed_credential_ids:
                        raise CredentialLeaseError(
                            "Credential access is not permitted."
                        )

                    if (
                        record is None
                        or record.status != "active"
                        or record.revision != expected_revision
                    ):
                        self._values.pop(credential_id, None)
                        self._lifecycle_guards.pop(credential_id, None)
                        links = {
                            link for link in self._registry_links
                            if link[2] == credential_id
                        }
                        self._registry_links.difference_update(links)
                        stale = True
                    else:
                        value = self._values.get(credential_id)
                        if value is None:
                            raise CredentialLeaseError(
                                "Credential is unavailable in this lease."
                            )
                        return value
        except CredentialLeaseError:
            raise
        except Exception:
            # Storage failure must never permit stale credential access.
            with self._lock:
                self._values.pop(credential_id, None)
                self._lifecycle_guards.pop(credential_id, None)
                links = {
                    link for link in self._registry_links
                    if link[2] == credential_id
                }
                self._registry_links.difference_update(links)
            stale = True

        for registry_ref, registered_identity, registered_id in links:
            registry = registry_ref()
            if registry is not None:
                registry._unregister(
                    registered_identity, registered_id, self
                )

        if stale:
            raise CredentialLeaseError(
                "Credential lifecycle state changed; lease access is revoked."
            )

        raise CredentialLeaseError("Credential is unavailable in this lease.")

    def bind_lifecycle_guard(
        self,
        credential_id: str,
        storage: CredentialLifecycleStorage,
        identity: CredentialIdentity,
        revision: int,
    ) -> None:
        """Bind a stored value to its persisted lifecycle revision."""
        if not isinstance(storage, CredentialLifecycleStorage):
            raise CredentialLeaseError("Invalid lifecycle storage.")
        if not isinstance(identity, CredentialIdentity):
            raise CredentialLeaseError("Invalid lifecycle identity.")
        if identity.credential_id != credential_id:
            raise CredentialLeaseError("Lifecycle identity mismatch.")
        if storage.permitted_scope != identity.scope:
            raise CredentialLeaseError("Lifecycle scope mismatch.")
        if storage.owner_id != identity.owner_id:
            raise CredentialLeaseError("Lifecycle owner mismatch.")
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 1:
            raise CredentialLeaseError("Invalid lifecycle revision.")

        with self._lock:
            if self._closed:
                raise CredentialLeaseError("Credential lease is closed.")
            if credential_id not in self._values:
                raise CredentialLeaseError("Credential is unavailable in this lease.")
            self._lifecycle_guards[credential_id] = (
                storage, identity, revision
            )

    def store(
        self,
        credential_id: str,
        value: CredentialValue,
        *,
        execution_id: str,
        harness_id: str,
    ) -> None:
        """Add one resolved credential to this execution's lease."""
        with self._lock:
            if self._closed:
                raise CredentialLeaseError("Credential lease is closed.")
            if execution_id != self._execution_id:
                raise CredentialLeaseError("Execution identity mismatch.")
            if harness_id != self._harness_id:
                raise CredentialLeaseError("Harness identity mismatch.")
            if credential_id not in self._allowed_credential_ids:
                raise CredentialLeaseError("Credential access is not permitted.")
            if not isinstance(value, CredentialValue):
                raise CredentialLeaseError("Invalid credential value.")
            if credential_id in self._values:
                raise CredentialLeaseError("Credential already exists in this lease.")
            self._values[credential_id] = value

    def invalidate(self, credential_id: str) -> bool:
        """Remove one credential and detach its lifecycle registrations."""
        with self._lock:
            if credential_id not in self._values:
                return False
            self._values.pop(credential_id, None)
            self._lifecycle_guards.pop(credential_id, None)
            links = {
                link for link in self._registry_links
                if link[2] == credential_id
            }
            self._registry_links.difference_update(links)

        for registry_ref, identity, registered_id in links:
            registry = registry_ref()
            if registry is not None:
                registry._unregister(identity, registered_id, self)
        return True

    def _attach_registry_link(self, registry, identity, credential_id) -> None:
        with self._lock:
            if self._closed:
                raise CredentialLeaseError("Credential lease is closed.")
            if credential_id not in self._values:
                raise CredentialLeaseError("Credential is unavailable in this lease.")
            self._registry_links.add((ref(registry), identity, credential_id))

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._values.clear()
            self._lifecycle_guards.clear()
            self._closed = True
            links = tuple(self._registry_links)
            self._registry_links.clear()

        for registry_ref, identity, credential_id in links:
            registry = registry_ref()
            if registry is not None:
                registry._unregister(identity, credential_id, self)

    def __enter__(self):
        with self._lock:
            if self._closed:
                raise CredentialLeaseError("Credential lease is closed.")
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> bool:
        self.close()
        return False

    def __repr__(self) -> str:
        return (
            "CredentialLease("
            f"execution_id={self._execution_id!r}, "
            f"harness_id={self._harness_id!r}, "
            f"closed={self.closed}, values=[REDACTED])"
        )

    __str__ = __repr__


class CredentialLeaseRegistry:
    """Tracks active leases by scope-qualified credential identity."""

    def __init__(self) -> None:
        self._lock = RLock()
        self._leases: dict[
            CredentialIdentity, dict[str, WeakSet[CredentialLease]]
        ] = {}

    @contextmanager
    def synchronized(self):
        """Serialize lifecycle checks, registration and invalidation."""
        with self._lock:
            yield

    def register(
        self,
        identity: CredentialIdentity,
        lease: CredentialLease,
        credential_id: str,
    ) -> None:
        if not isinstance(identity, CredentialIdentity):
            raise CredentialLeaseError("Invalid credential identity.")
        if not isinstance(lease, CredentialLease):
            raise CredentialLeaseError("Invalid credential lease.")
        if not isinstance(credential_id, str) or not credential_id.strip():
            raise CredentialLeaseError("Invalid credential identity.")
        if identity.credential_id != credential_id:
            raise CredentialLeaseError("Credential identity mismatch.")

        with self._lock:
            by_id = self._leases.setdefault(identity, {})
            leases = by_id.setdefault(credential_id, WeakSet())
            leases.add(lease)

        try:
            lease._attach_registry_link(self, identity, credential_id)
        except Exception:
            self._unregister(identity, credential_id, lease)
            raise

    def _unregister(
        self,
        identity: CredentialIdentity,
        credential_id: str,
        lease: CredentialLease,
    ) -> None:
        with self._lock:
            by_id = self._leases.get(identity)
            if by_id is None:
                return
            leases = by_id.get(credential_id)
            if leases is not None:
                leases.discard(lease)
                if not leases:
                    by_id.pop(credential_id, None)
            if not by_id:
                self._leases.pop(identity, None)

    def invalidate(self, identity: CredentialIdentity) -> int:
        """Invalidate this identity in every currently registered lease."""
        if not isinstance(identity, CredentialIdentity):
            raise CredentialLeaseError("Invalid credential identity.")

        with self._lock:
            by_id = self._leases.get(identity)
            if not by_id:
                return 0
            snapshot = [
                (credential_id, tuple(leases))
                for credential_id, leases in by_id.items()
            ]

        invalidated = 0
        for credential_id, leases in snapshot:
            for lease in leases:
                if lease.invalidate(credential_id):
                    invalidated += 1
        return invalidated

    def active_lease_count(self, identity: CredentialIdentity) -> int:
        if not isinstance(identity, CredentialIdentity):
            raise CredentialLeaseError("Invalid credential identity.")
        with self._lock:
            by_id = self._leases.get(identity, {})
            return len({
                lease
                for leases in by_id.values()
                for lease in tuple(leases)
            })
