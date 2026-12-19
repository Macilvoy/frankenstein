"""Narrow subprocess environment and execution-scoped credential helpers."""
from __future__ import annotations

import os

from core.credentials.preparation import PreparedCredentialDelivery
from core.credentials.delivery import CredentialDeliveryError
from core.credentials.redaction import SecretRedactor
from .contracts import HarnessExecutionError


def build_subprocess_environment(
    delivery: PreparedCredentialDelivery | None,
    *,
    harness_id: str,
) -> tuple[dict[str, str], SecretRedactor | None]:
    """Build a minimal inherited environment plus explicitly authorized secrets."""
    names = (
        ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE",
         "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PATHEXT", "COMSPEC",
         "HOMEDRIVE", "HOMEPATH")
        if os.name == "nt"
        else ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR")
    )
    environment = {
        name: value for name in names
        if isinstance((value := os.environ.get(name)), str)
    }
    if delivery is None:
        return environment, None
    if delivery.harness_id != harness_id:
        raise HarnessExecutionError("Prepared credential harness identity mismatch.")
    if delivery.method != "environment":
        raise HarnessExecutionError(
            "This adapter supports only explicitly prepared environment delivery."
        )
    if set(delivery.environment_bindings) != set(delivery.credential_ids):
        raise HarnessExecutionError("Prepared credential bindings are incomplete.")
    try:
        delivery._capabilities.validate_delivery(
            delivery.method,
            credential_ids=tuple(delivery.credential_ids),
            environment_names=tuple(delivery.environment_bindings.values()),
        )
    except CredentialDeliveryError:
        raise HarnessExecutionError(
            "Prepared credential delivery failed capability validation."
        ) from None

    redactor = SecretRedactor()
    try:
        for credential_id in delivery.credential_ids:
            value = delivery.get_credential(credential_id)
            environment_name = delivery.environment_bindings.get(credential_id)
            if not isinstance(environment_name, str) or not environment_name:
                raise HarnessExecutionError(
                    "Prepared credential environment binding is missing."
                )
            if any(
                name.casefold() == environment_name.casefold()
                for name in environment
            ):
                raise HarnessExecutionError(
                    "Credential environment binding collides with the base environment."
                )
            redactor.register(value)
            environment[environment_name] = value.reveal()
    except Exception:
        redactor.abort()
        raise
    return environment, redactor
