"""Validate and prepare execution-scoped credential delivery."""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Iterable

from .delivery import (
    CredentialDeliveryError,
    HarnessCredentialCapabilities,
)
from .leases import CredentialLease, CredentialLeaseError
from .providers import CredentialValue


class PreparedCredentialDelivery:
    """Validated delivery permissions bound to one execution lease."""

    __slots__ = (
        "_lease",
        "_capabilities",
        "_method",
        "_credential_ids",
        "_environment_bindings",
    )

    def __init__(
        self,
        *,
        lease: CredentialLease,
        capabilities: HarnessCredentialCapabilities,
        method: str,
        credential_ids: frozenset[str],
        environment_bindings: Mapping[str, str],
    ) -> None:
        self._lease = lease
        self._capabilities = capabilities
        self._method = method
        self._credential_ids = credential_ids
        self._environment_bindings = MappingProxyType(
            dict(environment_bindings)
        )

    @property
    def execution_id(self) -> str:
        return self._lease.execution_id

    @property
    def harness_id(self) -> str:
        return self._lease.harness_id

    @property
    def method(self) -> str:
        return self._method

    @property
    def credential_ids(self) -> frozenset[str]:
        return self._credential_ids

    @property
    def environment_bindings(self) -> Mapping[str, str]:
        return self._environment_bindings

    def get_credential(self, credential_id: str) -> CredentialValue:
        if credential_id not in self._credential_ids:
            raise CredentialDeliveryError(
                "Credential is not authorized for this delivery."
            )
        try:
            return self._lease.get(
                credential_id,
                execution_id=self.execution_id,
                harness_id=self.harness_id,
            )
        except CredentialLeaseError:
            raise CredentialDeliveryError(
                "Credential lease is unavailable or invalid."
            ) from None

    def get_environment_credential(
        self, environment_name: str
    ) -> CredentialValue:
        if self._method != "environment":
            raise CredentialDeliveryError(
                "This delivery does not use environment variables."
            )
        credential_id = next(
            (
                key for key, value in self._environment_bindings.items()
                if value == environment_name
            ),
            None,
        )
        if credential_id is None:
            raise CredentialDeliveryError(
                "Environment variable is not authorized for this delivery."
            )
        return self.get_credential(credential_id)

    def close(self) -> None:
        """Close the underlying execution lease at the terminal boundary."""
        self._lease.close()

    def __repr__(self) -> str:
        return (
            "PreparedCredentialDelivery("
            f"execution_id={self.execution_id!r}, "
            f"harness_id={self.harness_id!r}, "
            f"method={self.method!r}, "
            f"credential_ids={self.credential_ids!r}, "
            "values=[REDACTED])"
        )

    __str__ = __repr__


def prepare_credential_delivery(
    *,
    lease: CredentialLease,
    capabilities: HarnessCredentialCapabilities,
    method: str,
    credential_ids: Iterable[str],
    environment_bindings: Mapping[str, str] | None = None,
) -> PreparedCredentialDelivery:
    """Validate all permissions before making a delivery available."""

    if not isinstance(lease, CredentialLease):
        raise CredentialDeliveryError("Invalid credential lease.")
    if not isinstance(capabilities, HarnessCredentialCapabilities):
        raise CredentialDeliveryError("Invalid harness capabilities.")
    if lease.closed:
        raise CredentialDeliveryError("Credential lease is closed.")
    if lease.harness_id != capabilities.harness_id:
        raise CredentialDeliveryError("Harness identity mismatch.")

    if isinstance(credential_ids, (str, bytes)):
        raise CredentialDeliveryError(
            "Credential permissions must be an explicit collection."
        )
    try:
        requested = tuple(credential_ids)
    except TypeError:
        raise CredentialDeliveryError(
            "Invalid credential permissions."
        ) from None

    if any(not isinstance(item, str) or not item.strip() for item in requested):
        raise CredentialDeliveryError("Invalid credential permission.")
    if len(requested) != len(set(requested)):
        raise CredentialDeliveryError("Duplicate credential permission.")
    if not requested:
        raise CredentialDeliveryError("At least one credential must be authorized.")

    requested_ids = frozenset(requested)
    if not requested_ids.issubset(lease.allowed_credential_ids):
        raise CredentialDeliveryError(
            "Requested credentials exceed the execution lease allowlist."
        )

    if environment_bindings is None:
        bindings = {}
    elif isinstance(environment_bindings, Mapping):
        bindings = dict(environment_bindings)
    else:
        raise CredentialDeliveryError("Invalid environment bindings.")

    for credential_id, environment_name in bindings.items():
        if (
            not isinstance(credential_id, str)
            or not credential_id.strip()
            or not isinstance(environment_name, str)
            or not environment_name.strip()
        ):
            raise CredentialDeliveryError("Invalid environment binding.")

    if method == "environment":
        if set(bindings) != set(requested_ids):
            raise CredentialDeliveryError(
                "Every authorized credential requires an explicit environment binding."
            )
        environment_names = tuple(bindings.values())
        if len(environment_names) != len(set(environment_names)):
            raise CredentialDeliveryError(
                "Multiple credentials cannot share an environment variable."
            )
    elif bindings:
        raise CredentialDeliveryError(
            "Environment bindings are only valid for environment delivery."
        )
        environment_names = ()
    else:
        environment_names = ()

    try:
        capabilities.validate_delivery(
            method,
            credential_ids=requested,
            environment_names=environment_names,
        )

        # Confirm that every requested value exists in this live lease.
        for credential_id in requested:
            lease.get(
                credential_id,
                execution_id=lease.execution_id,
                harness_id=lease.harness_id,
            )
    except CredentialDeliveryError:
        raise
    except CredentialLeaseError:
        raise CredentialDeliveryError(
            "Credential lease does not contain every requested credential."
        ) from None

    return PreparedCredentialDelivery(
        lease=lease,
        capabilities=capabilities,
        method=method,
        credential_ids=requested_ids,
        environment_bindings=bindings,
    )
