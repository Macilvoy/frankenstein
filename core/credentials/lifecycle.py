"""Non-secret credential expiration and rotation-policy status evaluation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping

from .references import CredentialReference


class CredentialLifecycleError(ValueError):
    """Raised when credential lifecycle metadata is invalid."""


@dataclass(frozen=True, slots=True)
class CredentialLifecycleStatus:
    """Non-secret lifecycle state for one credential reference."""

    state: str
    expires_at: datetime | None
    warning: bool
    rotation_due: bool = False
    rotation_due_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.state not in {"valid", "expiring_soon", "rotation_due", "expired"}:
            raise CredentialLifecycleError("Invalid credential lifecycle state.")
        if self.rotation_due and self.rotation_due_at is None:
            raise CredentialLifecycleError("Inconsistent rotation-due state.")


def _parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise CredentialLifecycleError("Invalid credential expiration metadata.")

    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value

    try:
        parsed = datetime.fromisoformat(normalized)
    except (TypeError, ValueError):
        raise CredentialLifecycleError(
            "Invalid credential expiration metadata."
        ) from None

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise CredentialLifecycleError(
            "Credential expiration must include a timezone."
        )

    return parsed.astimezone(timezone.utc)


def evaluate_credential_lifecycle(
    reference: CredentialReference,
    *,
    now: datetime | None = None,
) -> CredentialLifecycleStatus:
    """Evaluate expiration and rotation status without resolving secrets."""

    if not isinstance(reference, CredentialReference):
        raise CredentialLifecycleError("Invalid credential reference.")

    metadata: Mapping[str, Any] = reference.metadata or {}
    expires_value = metadata.get("expires_at")
    rotation = metadata.get("rotation")

    reminder_days = 0
    interval_days = None
    last_rotated_at = None

    if rotation is not None:
        if not isinstance(rotation, Mapping):
            raise CredentialLifecycleError("Invalid credential rotation policy.")

        if rotation.get("policy", "manual") != "manual":
            raise CredentialLifecycleError("Unsupported credential rotation policy.")

        reminder_days = rotation.get("reminder_days", 0)
        if (
            isinstance(reminder_days, bool)
            or not isinstance(reminder_days, int)
            or reminder_days < 0
        ):
            raise CredentialLifecycleError("Invalid credential reminder interval.")

        interval_days = rotation.get("interval_days")
        last_rotated_value = rotation.get("last_rotated_at")

        if (interval_days is None) != (last_rotated_value is None):
            raise CredentialLifecycleError(
                "Rotation interval and last-rotated timestamp must be configured together."
            )

        if interval_days is not None:
            if (
                isinstance(interval_days, bool)
                or not isinstance(interval_days, int)
                or interval_days < 1
            ):
                raise CredentialLifecycleError("Invalid credential rotation interval.")

            last_rotated_at = _parse_timestamp(last_rotated_value)

    expiration = _parse_timestamp(expires_value) if expires_value is not None else None

    if expiration is None and interval_days is None:
        return CredentialLifecycleStatus(
            state="valid",
            expires_at=None,
            warning=False,
        )

    if now is None:
        current = datetime.now(timezone.utc)
    else:
        if (
            not isinstance(now, datetime)
            or now.tzinfo is None
            or now.utcoffset() is None
        ):
            raise CredentialLifecycleError("Lifecycle clock must be timezone-aware.")
        current = now.astimezone(timezone.utc)

    warning = False
    if expiration is not None and reminder_days:
        warning = (
            current < expiration
            and (expiration - current).total_seconds() <= reminder_days * 86400
        )

    rotation_due_at = None
    rotation_due = False
    if interval_days is not None and last_rotated_at is not None:
        from datetime import timedelta
        try:
            rotation_due_at = last_rotated_at + timedelta(days=interval_days)
        except OverflowError:
            raise CredentialLifecycleError(
                "Credential rotation schedule is out of range."
            ) from None
        rotation_due = current >= rotation_due_at

    if expiration is not None and current >= expiration:
        state = "expired"
    elif rotation_due:
        state = "rotation_due"
    elif warning:
        state = "expiring_soon"
    else:
        state = "valid"

    return CredentialLifecycleStatus(
        state=state,
        expires_at=expiration,
        warning=warning,
        rotation_due=rotation_due,
        rotation_due_at=rotation_due_at,
    )
