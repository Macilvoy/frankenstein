from datetime import datetime, timedelta, timezone

import pytest

from core.credentials.retention import (
    DEFAULT_RETENTION,
    CredentialAuditRetentionError,
    archive_eligible_audit_events,
    retention_policy_from_data,
)


def policy(**overrides):
    values = dict(DEFAULT_RETENTION)
    values.update(overrides)
    return values


def data(retention=None):
    return {
        "schema_version": 1,
        "audit": {
            "retention": policy() if retention is None else retention
        },
    }


class RecordingAudit:
    def __init__(self):
        self.cutoffs = []

    def archive_before(self, cutoff):
        self.cutoffs.append(cutoff)
        return ("archived",)


def test_default_policy_archives_after_90_days():
    assert DEFAULT_RETENTION == {
        "archive_after_days": 90,
        "archive_retention_days": None,
        "automatic_deletion": False,
    }


def test_valid_policy_requires_indefinite_archive_retention():
    assert retention_policy_from_data(data()) == DEFAULT_RETENTION


@pytest.mark.parametrize(
    "overrides",
    [
        {"archive_retention_days": 365},
        {"archive_retention_days": 1},
        {"automatic_deletion": True},
    ],
)
def test_finite_retention_or_deletion_is_rejected(overrides):
    with pytest.raises(CredentialAuditRetentionError):
        retention_policy_from_data(data(policy(**overrides)))


@pytest.mark.parametrize(
    "retention",
    [
        {},
        {"archive_after_days": 0, "archive_retention_days": None,
         "automatic_deletion": False},
        {"archive_after_days": -1, "archive_retention_days": None,
         "automatic_deletion": False},
        {"archive_after_days": 90, "archive_retention_days": None,
         "automatic_deletion": True},
        {"archive_after_days": 90, "archive_retention_days": 30,
         "automatic_deletion": False},
        {"archive_after_days": 90, "archive_retention_days": None,
         "automatic_deletion": False, "delete_after_days": 30},
    ],
)
def test_invalid_retention_policies_are_rejected(retention):
    with pytest.raises(CredentialAuditRetentionError):
        retention_policy_from_data(data(retention))


def test_archive_cutoff_is_exactly_90_days(tmp_path):
    audit = RecordingAudit()
    now = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)

    result = archive_eligible_audit_events(audit, now=now)

    assert result == ("archived",)
    assert audit.cutoffs == [now - timedelta(days=90)]


def test_custom_archive_threshold_is_respected():
    audit = RecordingAudit()
    now = datetime(2026, 12, 13, tzinfo=timezone.utc)
    active = policy(archive_after_days=30)

    archive_eligible_audit_events(audit, active, now=now)

    assert audit.cutoffs == [now - timedelta(days=30)]


def test_timezone_aware_non_utc_clock_is_normalized():
    audit = RecordingAudit()
    now = datetime.fromisoformat("2026-12-13T14:00:00+02:00")

    archive_eligible_audit_events(audit, now=now)

    assert audit.cutoffs[0].tzinfo == timezone.utc
    assert audit.cutoffs[0].hour == 12


@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 12, 13),
        "2026-12-13T00:00:00Z",
    ],
)
def test_naive_or_invalid_clock_is_rejected(now):
    audit = RecordingAudit()

    with pytest.raises(CredentialAuditRetentionError):
        archive_eligible_audit_events(audit, now=now)


def test_archival_failure_is_wrapped_without_leaking_exception():
    class BrokenAudit:
        def archive_before(self, cutoff):
            raise RuntimeError("private storage failure")

    with pytest.raises(
        CredentialAuditRetentionError,
        match="Audit archival failed",
    ) as error:
        archive_eligible_audit_events(
            BrokenAudit(),
            now=datetime.now(timezone.utc),
        )

    assert "private storage failure" not in str(error.value)


def test_policy_rejects_boolean_archive_threshold():
    with pytest.raises(CredentialAuditRetentionError):
        retention_policy_from_data(
            data(policy(archive_after_days=True))
        )
