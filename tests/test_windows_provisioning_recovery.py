from __future__ import annotations

import pytest

from integrations.windows_provisioning_recovery import (
    ProvisioningResourceObservation,
    WindowsProvisioningRecoveryCoordinator,
)


class FakeSession:
    transaction_id = "tx-recovery"

    def __init__(self, records, actions):
        self.records = tuple(records)
        self.actions = tuple(actions)
        self.calls = 0
        self.last_observed = None

    def recovery_snapshot(self, observed):
        self.calls += 1
        self.last_observed = dict(observed)
        return self.records, self.actions


def event(name, resource_id=None, previous=None, desired=None):
    return {
        "event": name,
        "resource_id": resource_id,
        "previous_value": previous,
        "desired_value": desired,
    }


def observation(resource_id, identity, value, source="directory_handle"):
    return ProvisioningResourceObservation(resource_id, identity, value, source)


def coordinator(session, identities=None):
    return WindowsProvisioningRecoveryCoordinator(
        session,
        expected_identities=identities or {"config": "volume:1/file:42", "acl": "volume:1/file:43"},
    )


def test_recovery_report_requires_matching_identity_and_records_evidence_source():
    from integrations.windows_provisioning_journal import ProvisioningRecoveryAction

    records = (
        event("started"),
        event("resource_intent", "config", "old", "new"),
        event("resource_applied", "config"),
        event("resource_verified", "config"),
    )
    session = FakeSession(records, (
        ProvisioningRecoveryAction("config", "restore_previous_value", "old", "new"),
    ))
    report = coordinator(session).assess({
        "config": observation("config", "volume:1/file:42", "new", "file_handle")
    })

    resource = report.resources[0]
    assert resource.status == "restore_previous_value"
    assert resource.identity_matched is True
    assert resource.expected_identity == "volume:1/file:42"
    assert resource.observed_identity == "volume:1/file:42"
    assert resource.evidence_source == "file_handle"
    assert session.last_observed == {"config": "new"}
    assert report.automatic_recovery_performed is False
    assert report.mutation_authorized is False


def test_identity_mismatch_is_not_passed_to_recovery_planner():
    from integrations.windows_provisioning_journal import ProvisioningRecoveryAction

    records = (
        event("started"),
        event("resource_intent", "config", "old", "new"),
        event("resource_applied", "config"),
    )
    session = FakeSession(records, (
        ProvisioningRecoveryAction("config", "manual_reconciliation_required", "old", "new"),
    ))
    report = coordinator(session).assess({
        "config": observation("config", "different-object", "new")
    })

    resource = report.resources[0]
    assert resource.status == "identity_mismatch_manual_reconciliation"
    assert resource.observed_value is None
    assert resource.identity_matched is False
    assert session.last_observed == {}


def test_missing_observation_and_missing_identity_binding_are_manual():
    records = (
        event("started"),
        event("resource_intent", "config", "old", "new"),
        event("resource_applied", "config"),
        event("resource_intent", "unknown", "a", "b"),
        event("resource_applied", "unknown"),
    )
    session = FakeSession(records, ())
    report = coordinator(session, {"config": "volume:1/file:42"}).assess({})

    assert report.resources[0].status == "manual_reconciliation_required"
    assert report.resources[1].status == "missing_identity_binding_manual_reconciliation"


def test_recovery_report_handles_empty_and_terminal_transactions():
    empty = coordinator(FakeSession((), ())).assess({})
    assert empty.transaction_status == "empty"
    assert empty.resources == ()

    committed = coordinator(
        FakeSession((event("started"), event("committed")), ())
    ).assess({})
    assert committed.transaction_status == "committed"


def test_observations_require_consistent_ids_identity_value_and_source():
    session = FakeSession((), ())
    assessor = coordinator(session)
    with pytest.raises(ValueError, match="matching resource ID"):
        assessor.assess({"config": observation("other", "volume:1/file:42", "x")})
    with pytest.raises(ValueError, match="matching resource ID"):
        assessor.assess({"config": observation("config", "", "x")})
    with pytest.raises(ValueError, match="matching resource ID"):
        assessor.assess({"config": observation("config", "volume:1/file:42", "x", "")})
    with pytest.raises(ValueError, match="matching resource ID"):
        assessor.assess({"config": ProvisioningResourceObservation("config", None, "x", "handle")})


def test_coordinator_requires_verified_session_and_reviewed_identity_bindings():
    with pytest.raises(ValueError, match="verified read-only"):
        WindowsProvisioningRecoveryCoordinator(
            object(), expected_identities={"config": "identity"}
        )
    with pytest.raises(ValueError, match="expected resource identities"):
        WindowsProvisioningRecoveryCoordinator(FakeSession((), ()), expected_identities={})
