import pytest
from datetime import datetime, timezone

from core.credentials.lifecycle import (
    CredentialLifecycleError,
    evaluate_credential_lifecycle,
)
from core.credentials.references import CredentialReference


def make_reference(metadata):
    return CredentialReference(
        id="api-key",
        scope="project",
        provider="env",
        key="TEST_API_KEY",
        metadata=metadata,
    )


def test_reference_without_expiration_is_valid():
    result = evaluate_credential_lifecycle(make_reference({}))
    assert result.state == "valid"
    assert result.expires_at is None
    assert result.warning is False


def test_expiration_outside_warning_window_is_valid():
    result = evaluate_credential_lifecycle(
        make_reference({
            "expires_at": "2030-02-01T00:00:00Z",
            "rotation": {"policy": "manual", "reminder_days": 30},
        }),
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
    )
    assert result.state == "valid"
    assert result.warning is False


def test_expiration_inside_warning_window_warns():
    result = evaluate_credential_lifecycle(
        make_reference({
            "expires_at": "2030-01-31T00:00:00Z",
            "rotation": {"policy": "manual", "reminder_days": 30},
        }),
        now=datetime(2030, 1, 15, tzinfo=timezone.utc),
    )
    assert result.state == "expiring_soon"
    assert result.warning is True


def test_exact_warning_window_boundary_warns():
    result = evaluate_credential_lifecycle(
        make_reference({
            "expires_at": "2030-01-31T00:00:00Z",
            "rotation": {"policy": "manual", "reminder_days": 30},
        }),
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
    )
    assert result.state == "expiring_soon"


def test_expired_reference_is_expired_not_expiring_soon():
    result = evaluate_credential_lifecycle(
        make_reference({
            "expires_at": "2030-01-01T00:00:00Z",
            "rotation": {"policy": "manual", "reminder_days": 30},
        }),
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
    )
    assert result.state == "expired"
    assert result.warning is False


def test_timezone_offsets_are_normalized():
    result = evaluate_credential_lifecycle(
        make_reference({"expires_at": "2030-01-01T01:00:00+01:00"}),
        now=datetime(2029, 12, 31, 23, 0, tzinfo=timezone.utc),
    )
    assert result.state == "valid"
    assert result.expires_at == datetime(2030, 1, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize("metadata", [
    {"expires_at": "invalid"},
    {"expires_at": "2030-01-01T00:00:00"},
    {"expires_at": 123},
    {"expires_at": "2030-01-01T00:00:00Z",
     "rotation": {"policy": "automatic"}},
    {"expires_at": "2030-01-01T00:00:00Z",
     "rotation": {"policy": "manual", "reminder_days": -1}},
    {"expires_at": "2030-01-01T00:00:00Z",
     "rotation": {"policy": "manual", "reminder_days": True}},
    {"expires_at": "2030-01-01T00:00:00Z",
     "rotation": "manual"},
])
def test_invalid_lifecycle_metadata_fails_closed(metadata):
    with pytest.raises(CredentialLifecycleError):
        evaluate_credential_lifecycle(
            make_reference(metadata),
            now=datetime(2029, 1, 1, tzinfo=timezone.utc),
        )


def test_naive_evaluation_time_is_rejected():
    with pytest.raises(CredentialLifecycleError):
        evaluate_credential_lifecycle(
            make_reference({"expires_at": "2030-01-01T00:00:00Z"}),
            now=datetime(2029, 1, 1),
        )


def test_zero_reminder_days_does_not_warn_before_expiration():
    result = evaluate_credential_lifecycle(
        make_reference({
            "expires_at": "2030-01-02T00:00:00Z",
            "rotation": {"policy": "manual", "reminder_days": 0},
        }),
        now=datetime(2030, 1, 1, tzinfo=timezone.utc),
    )
    assert result.state == "valid"
    assert result.warning is False


def test_rotation_schedule_not_yet_due():
    result = evaluate_credential_lifecycle(
        make_reference({
            "rotation": {
                "policy": "manual",
                "interval_days": 90,
                "last_rotated_at": "2030-01-01T00:00:00Z",
            },
        }),
        now=datetime(2030, 3, 1, tzinfo=timezone.utc),
    )
    assert result.state == "valid"
    assert result.rotation_due is False
    assert result.rotation_due_at == datetime(2030, 4, 1, tzinfo=timezone.utc)


def test_rotation_schedule_becomes_due_at_exact_boundary():
    result = evaluate_credential_lifecycle(
        make_reference({
            "rotation": {
                "policy": "manual",
                "interval_days": 90,
                "last_rotated_at": "2030-01-01T00:00:00Z",
            },
        }),
        now=datetime(2030, 4, 1, tzinfo=timezone.utc),
    )
    assert result.state == "rotation_due"
    assert result.rotation_due is True


def test_rotation_due_after_boundary():
    result = evaluate_credential_lifecycle(
        make_reference({
            "rotation": {
                "policy": "manual",
                "interval_days": 30,
                "last_rotated_at": "2030-01-01T00:00:00Z",
            },
        }),
        now=datetime(2030, 2, 15, tzinfo=timezone.utc),
    )
    assert result.state == "rotation_due"
    assert result.rotation_due is True


def test_rotation_due_and_expiration_warning_are_independent():
    result = evaluate_credential_lifecycle(
        make_reference({
            "expires_at": "2030-02-15T00:00:00Z",
            "rotation": {
                "policy": "manual",
                "reminder_days": 30,
                "interval_days": 30,
                "last_rotated_at": "2030-01-01T00:00:00Z",
            },
        }),
        now=datetime(2030, 2, 1, tzinfo=timezone.utc),
    )
    assert result.state == "rotation_due"
    assert result.rotation_due is True
    assert result.warning is True


def test_expiration_takes_precedence_but_rotation_due_remains_visible():
    result = evaluate_credential_lifecycle(
        make_reference({
            "expires_at": "2030-02-01T00:00:00Z",
            "rotation": {
                "policy": "manual",
                "interval_days": 30,
                "last_rotated_at": "2030-01-01T00:00:00Z",
            },
        }),
        now=datetime(2030, 2, 2, tzinfo=timezone.utc),
    )
    assert result.state == "expired"
    assert result.rotation_due is True


@pytest.mark.parametrize("rotation", [
    {"policy": "manual", "interval_days": 30},
    {"policy": "manual", "last_rotated_at": "2030-01-01T00:00:00Z"},
    {"policy": "manual", "interval_days": 0,
     "last_rotated_at": "2030-01-01T00:00:00Z"},
    {"policy": "manual", "interval_days": True,
     "last_rotated_at": "2030-01-01T00:00:00Z"},
    {"policy": "manual", "interval_days": 30,
     "last_rotated_at": "2030-01-01T00:00:00"},
])
def test_invalid_rotation_schedule_fails_closed(rotation):
    with pytest.raises(CredentialLifecycleError):
        evaluate_credential_lifecycle(
            make_reference({"rotation": rotation}),
            now=datetime(2030, 2, 1, tzinfo=timezone.utc),
        )


def test_rotation_due_requires_a_scheduled_deadline():
    from core.credentials.lifecycle import CredentialLifecycleStatus

    with pytest.raises(CredentialLifecycleError):
        CredentialLifecycleStatus(
            state="rotation_due",
            expires_at=None,
            warning=False,
            rotation_due=True,
            rotation_due_at=None,
        )


def test_future_rotation_deadline_is_valid_before_due_date():
    from core.credentials.lifecycle import CredentialLifecycleStatus

    deadline = datetime(2030, 1, 1, tzinfo=timezone.utc)
    result = CredentialLifecycleStatus(
        state="valid",
        expires_at=None,
        warning=False,
        rotation_due=False,
        rotation_due_at=deadline,
    )
    assert result.rotation_due is False
    assert result.rotation_due_at == deadline


def test_rotation_schedule_overflow_fails_closed():
    with pytest.raises(CredentialLifecycleError):
        evaluate_credential_lifecycle(
            make_reference({
                "rotation": {
                    "policy": "manual",
                    "interval_days": 1,
                    "last_rotated_at": "9999-12-31T23:59:59Z",
                },
            }),
            now=datetime(9999, 1, 1, tzinfo=timezone.utc),
        )
