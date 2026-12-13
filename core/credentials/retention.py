"""Credential audit archival policy enforcement."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from core.config.loader import ConfigError, load_config, validate_config


class CredentialAuditRetentionError(RuntimeError):
    """Invalid audit retention policy or archival failure."""


DEFAULT_RETENTION = {
    "archive_after_days": 90,
    "archive_retention_days": None,
    "automatic_deletion": False,
}


def retention_policy_from_data(data):
    try:
        validate_config(data, "credential-audit-retention")
        policy = dict(data["audit"]["retention"])
    except (ConfigError, KeyError, TypeError, ValueError):
        raise CredentialAuditRetentionError(
            "Audit retention policy is invalid."
        ) from None

    if (
        policy["archive_retention_days"] is not None
        or policy["automatic_deletion"] is not False
    ):
        raise CredentialAuditRetentionError(
            "Audit archives must be retained indefinitely; deletion is disabled."
        )
    return policy


def load_retention_policy(path: str | Path):
    try:
        data = load_config(path, "credential-audit-retention")
    except ConfigError:
        raise CredentialAuditRetentionError(
            "Audit retention policy is unavailable."
        ) from None
    return retention_policy_from_data(data)


def archive_eligible_audit_events(audit_storage, policy=None, *, now=None):
    """Archive eligible events; never delete audit records."""
    active = dict(DEFAULT_RETENTION if policy is None else policy)
    active = retention_policy_from_data({
        "schema_version": 1,
        "audit": {"retention": active},
    })

    current = now if now is not None else datetime.now(timezone.utc)
    if (
        not isinstance(current, datetime)
        or current.tzinfo is None
        or current.utcoffset() is None
    ):
        raise CredentialAuditRetentionError(
            "Retention clock must be timezone-aware."
        )

    cutoff = current.astimezone(timezone.utc) - timedelta(
        days=active["archive_after_days"]
    )
    try:
        return audit_storage.archive_before(cutoff)
    except Exception:
        raise CredentialAuditRetentionError(
            "Audit archival failed; records were not deleted."
        ) from None
