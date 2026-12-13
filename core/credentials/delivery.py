"""Declarative security contract for harness credential delivery."""

from dataclasses import dataclass
from typing import Iterable


class CredentialDeliveryError(ValueError):
    """Raised when a harness delivery contract is invalid."""


SUPPORTED_DELIVERY_METHODS = frozenset({
    "stdin",
    "ipc",
    "environment",
    "protected_file",
})


@dataclass(frozen=True, slots=True)
class HarnessCredentialCapabilities:
    """Security capabilities declared by one harness adapter."""

    harness_id: str
    supported_methods: frozenset[str]
    environment_allowlist: frozenset[str] = frozenset()
    subprocess_environment_control: bool = False
    prevents_model_context_exposure: bool = False
    execution_isolation: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.harness_id, str) or not self.harness_id.strip():
            raise CredentialDeliveryError("Invalid harness identity.")

        methods = self._normalize_collection(
            self.supported_methods, "delivery methods"
        )
        if not methods or not methods.issubset(SUPPORTED_DELIVERY_METHODS):
            raise CredentialDeliveryError("Unsupported credential delivery method.")

        allowlist = self._normalize_collection(
            self.environment_allowlist, "environment allowlist"
        )
        for name in allowlist:
            if (
                not name
                or not name.replace("_", "A").isalnum()
                or name[0].isdigit()
            ):
                raise CredentialDeliveryError(
                    "Invalid environment variable allowlist entry."
                )

        if allowlist and "environment" not in methods:
            raise CredentialDeliveryError(
                "Environment allowlist requires environment delivery support."
            )

        for field_name in (
            "subprocess_environment_control",
            "prevents_model_context_exposure",
            "execution_isolation",
        ):
            if type(getattr(self, field_name)) is not bool:
                raise CredentialDeliveryError(
                    f"Invalid harness capability: {field_name}."
                )

        object.__setattr__(self, "supported_methods", methods)
        object.__setattr__(self, "environment_allowlist", allowlist)

    @staticmethod
    def _normalize_collection(value: Iterable[str], label: str) -> frozenset[str]:
        if isinstance(value, (str, bytes)):
            raise CredentialDeliveryError(
                f"{label.capitalize()} must be an explicit collection."
            )
        try:
            items = tuple(value)
        except (TypeError, ValueError):
            raise CredentialDeliveryError(
                f"Invalid {label}."
            ) from None

        if any(not isinstance(item, str) or not item.strip() for item in items):
            raise CredentialDeliveryError(f"Invalid {label} entry.")
        if len(items) != len(set(items)):
            raise CredentialDeliveryError(f"Duplicate {label} entry.")
        return frozenset(items)

    def supports(self, method: str) -> bool:
        return method in self.supported_methods

    def validate_delivery(
        self,
        method: str,
        *,
        credential_ids: Iterable[str],
        environment_names: Iterable[str] = (),
    ) -> None:
        if not isinstance(method, str) or method not in SUPPORTED_DELIVERY_METHODS:
            raise CredentialDeliveryError("Unsupported credential delivery method.")

        if method not in self.supported_methods:
            raise CredentialDeliveryError(
                "Harness does not support the requested delivery method."
            )

        if self.prevents_model_context_exposure is not True:
            raise CredentialDeliveryError(
                "Harness cannot guarantee credentials remain outside model context."
            )

        if self.execution_isolation is not True:
            raise CredentialDeliveryError(
                "Harness does not declare execution isolation."
            )

        if method in {"stdin", "ipc", "protected_file"}:
            if not self.subprocess_environment_control:
                raise CredentialDeliveryError(
                    "Harness does not declare controlled execution boundaries."
                )

        try:
            credential_ids = tuple(credential_ids)
            environment_names = tuple(environment_names)
        except TypeError:
            raise CredentialDeliveryError(
                "Credential and environment permissions must be explicit collections."
            ) from None

        if (
            isinstance(credential_ids, (str, bytes))
            or isinstance(environment_names, (str, bytes))
        ):
            raise CredentialDeliveryError(
                "Credential and environment permissions must be explicit collections."
            )

        if any(not isinstance(item, str) or not item.strip()
               for item in credential_ids):
            raise CredentialDeliveryError("Invalid credential permission.")

        if len(credential_ids) != len(set(credential_ids)):
            raise CredentialDeliveryError("Duplicate credential permission.")

        if any(not isinstance(item, str) or not item.strip()
               for item in environment_names):
            raise CredentialDeliveryError("Invalid environment permission.")

        if len(environment_names) != len(set(environment_names)):
            raise CredentialDeliveryError("Duplicate environment permission.")

        if method == "environment":
            if not environment_names:
                raise CredentialDeliveryError(
                    "Environment delivery requires explicit variable names."
                )
            if not set(environment_names).issubset(self.environment_allowlist):
                raise CredentialDeliveryError(
                    "Environment delivery exceeds the harness allowlist."
                )
        elif environment_names:
            raise CredentialDeliveryError(
                "Environment variables are not valid for this delivery method."
            )
