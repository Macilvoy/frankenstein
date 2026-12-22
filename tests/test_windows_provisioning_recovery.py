from __future__ import annotations

from integrations.windows_provisioning_recovery import (
    WindowsProvisioningRecoveryCoordinator,
)


class FakeSession:
    transaction_id = "tx-recovery"

    def __init__(self, records, actions):
        self.records = tuple(records)
        self.actions = tuple(actions)
        self.calls = 0

    def recovery_snapshot(self, observed):
        self.calls += 1
        return self.records, self.actions


def event(name, resource_id=None, previous=None, desired=None):
    return {
        "event": name,
        "resource_id": resource_id,
        "previous_value": previous,
        "desired_value": desired,
    }


def test_recovery_report_classifies_resources_without_mutation():
    from integrations.windows_provisioning_journal import ProvisioningRecoveryAction

    records = (
        event("started"),
        event("resource_intent", "config", "old", "new"),
        event("resource_applied", "config"),
        event("resource_verified", "config"),
        event("resource_intent", "acl", "before", "after"),
        event("resource_applied", "acl"),
        event("resource_restored", "acl"),
    )
    actions = (
        ProvisioningRecoveryAction("config", "restore_previous_value", "old", "new"),
    )
    session = FakeSession(records, actions)
    report = WindowsProvisioningRecoveryCoordinator(session).assess(
        {"config": "new", "acl": "before"}
    )

    assert report.transaction_id == "tx-recovery"
    assert report.transaction_status == "recovery_required"
    assert report.event_count == 7
    assert [item.status for item in report.resources] == [
        "restore_previous_value", "already_restored"
    ]
    assert report.resources[0].apply_recorded
    assert report.resources[0].verification_recorded
    assert report.resources[1].restoration_recorded
    assert report.automatic_recovery_performed is False
    assert report.mutation_authorized is False
    assert session.calls == 1


def test_recovery_report_distinguishes_missing_and_unexpected_evidence():
    from integrations.windows_provisioning_journal import ProvisioningRecoveryAction

    records = (
        event("started"),
        event("resource_intent", "missing", "old", "new"),
        event("resource_applied", "missing"),
        event("resource_intent", "unexpected", "a", "b"),
        event("resource_applied", "unexpected"),
    )
    actions = (
        ProvisioningRecoveryAction(
            "missing", "manual_reconciliation_required", "old", "new"
        ),
        ProvisioningRecoveryAction(
            "unexpected", "unexpected_state_manual_reconciliation", "a", "b"
        ),
    )
    report = WindowsProvisioningRecoveryCoordinator(
        FakeSession(records, actions)
    ).assess({"unexpected": "other"})

    assert [item.status for item in report.resources] == [
        "manual_reconciliation_required",
        "unexpected_state_manual_reconciliation",
    ]
    assert report.resources[0].observed_value is None
    assert report.resources[1].observed_value == "other"


def test_recovery_report_handles_empty_and_terminal_transactions():
    empty = WindowsProvisioningRecoveryCoordinator(FakeSession((), ())).assess({})
    assert empty.transaction_status == "empty"
    assert empty.resources == ()

    committed = WindowsProvisioningRecoveryCoordinator(
        FakeSession((event("started"), event("committed")), ())
    ).assess({})
    assert committed.transaction_status == "committed"


def test_coordinator_requires_verified_session_snapshot_capability():
    import pytest

    with pytest.raises(ValueError, match="verified read-only"):
        WindowsProvisioningRecoveryCoordinator(object())
