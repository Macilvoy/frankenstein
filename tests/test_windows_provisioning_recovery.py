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

    def read_events(self):
        return self.records

    def resource_definitions(self):
        if any(item.get("resource_id") == "config_acl" for item in self.records):
            return {"config_acl": "C:/ProgramData/Frankenstein/config"}
        return {}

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


def test_directory_acl_observation_source_uses_handle_identity_and_dacl():
    from pathlib import Path
    from integrations.windows_acl_handles import WindowsDirectoryIdentity
    from integrations.windows_provisioning_recovery import WindowsDirectoryAclObservationSource

    class Handle:
        def __init__(self):
            self.closed = False
        def close(self):
            self.closed = True

    class Adapter:
        def __init__(self):
            self.handles = []
            self.identity_reads = 0
            self.dacl_reads = 0
            self.readonly_opens = 0
        def new_handle(self):
            handle = Handle()
            self.handles.append(handle)
            return handle
        def open_directory_root(self, root):
            return self.new_handle()
        def open_directory_child(self, parent, name, *, final):
            return self.new_handle()
        def open_directory_child_readonly(self, parent, name):
            self.readonly_opens += 1
            return self.new_handle()
        def handle_is_directory(self, handle):
            return True
        def handle_is_reparse_point(self, handle):
            return False
        def handle_identity(self, handle):
            self.identity_reads += 1
            return WindowsDirectoryIdentity(0x1234, 0x5678)
        def read_handle_dacl_sddl(self, handle):
            self.dacl_reads += 1
            return "D:P(A;;FA;;;SY)"

    adapter = Adapter()
    observation = WindowsDirectoryAclObservationSource(adapter).observe(
        "config_acl", Path("C:/ProgramData/Frankenstein/config")
    )
    assert observation.resource_id == "config_acl"
    assert observation.resource_identity == "windows:00001234:0000000000005678"
    assert observation.value == "D:P(A;;FA;;;SY)"
    assert observation.evidence_source == "windows_directory_handle:dacl"
    assert adapter.identity_reads == 2
    assert adapter.dacl_reads == 1
    assert adapter.readonly_opens == 1
    assert all(handle.closed for handle in adapter.handles)


def test_directory_acl_observation_rejects_reparse_point_and_identity_change():
    from pathlib import Path
    from integrations.windows_acl import WindowsAclError
    from integrations.windows_acl_handles import WindowsDirectoryIdentity
    from integrations.windows_provisioning_recovery import WindowsDirectoryAclObservationSource

    class Handle:
        def __init__(self):
            self.closed = False
        def close(self):
            self.closed = True

    class Adapter:
        def __init__(self, *, reparse=False, changing=False):
            self.handles = []
            self.reparse = reparse
            self.changing = changing
            self.reads = 0
        def new_handle(self):
            handle = Handle()
            self.handles.append(handle)
            return handle
        def open_directory_root(self, root): return self.new_handle()
        def open_directory_child(self, parent, name, *, final): return self.new_handle()
        def open_directory_child_readonly(self, parent, name): return self.new_handle()
        def handle_is_directory(self, handle): return True
        def handle_is_reparse_point(self, handle): return self.reparse
        def handle_identity(self, handle):
            self.reads += 1
            return WindowsDirectoryIdentity(1, self.reads if self.changing else 7)
        def read_handle_dacl_sddl(self, handle): return "D:P"

    for adapter in (Adapter(reparse=True), Adapter(changing=True)):
        with pytest.raises(WindowsAclError):
            WindowsDirectoryAclObservationSource(adapter).observe(
                "config_acl", Path("C:/ProgramData/Frankenstein/config")
            )
        assert all(handle.closed for handle in adapter.handles)



def test_assess_directories_uses_journal_recorded_path_for_native_evidence():
    from pathlib import Path
    from integrations.windows_acl_handles import WindowsDirectoryIdentity
    from integrations.windows_provisioning_recovery import WindowsDirectoryAclObservationSource
    from integrations.windows_provisioning_journal import ProvisioningRecoveryAction

    class Handle:
        def close(self):
            pass

    class Adapter:
        def open_directory_root(self, root): return Handle()
        def open_directory_child(self, parent, name, *, final): return Handle()
        def open_directory_child_readonly(self, parent, name): return Handle()
        def handle_is_directory(self, handle): return True
        def handle_is_reparse_point(self, handle): return False
        def handle_identity(self, handle): return WindowsDirectoryIdentity(0x1234, 0x5678)
        def read_handle_dacl_sddl(self, handle): return "D:P(A;;FA;;;SY)"

    session = FakeSession(
        (
            event("started"),
            event("resource_intent", "config_acl", "old", "new"),
            event("resource_applied", "config_acl"),
            event("resource_verified", "config_acl"),
        ),
        (ProvisioningRecoveryAction("config_acl", "restore_previous_value", "old", "new"),),
    )
    source = WindowsDirectoryAclObservationSource(Adapter())
    assessor = WindowsProvisioningRecoveryCoordinator(
        session,
        expected_identities={"config_acl": "windows:00001234:0000000000005678"},
        directory_observation_source=source,
    )
    report = assessor.assess_directories()

    resource = report.resources[0]
    assert resource.status == "restore_previous_value"
    assert resource.identity_matched is True
    assert resource.observed_value == "D:P(A;;FA;;;SY)"
    assert resource.evidence_source == "windows_directory_handle:dacl"
    assert session.last_observed == {"config_acl": "D:P(A;;FA;;;SY)"}
    assert report.automatic_recovery_performed is False
    assert report.mutation_authorized is False


def test_assess_directories_rejects_unconfigured_or_non_native_source():
    session = FakeSession((), ())
    plain = coordinator(session)
    with pytest.raises(ValueError, match="observation source"):
        plain.assess_directories()

    class LookalikeSource:
        def observe(self, resource_id, path):
            return observation(resource_id, "identity", "value", "fabricated")

    with pytest.raises(ValueError, match="native Windows directory"):
        WindowsProvisioningRecoveryCoordinator(
            session,
            expected_identities={"config": "identity"},
            directory_observation_source=LookalikeSource(),
        )


def test_assess_directories_rejects_invalid_resource_paths_before_observation():
    from pathlib import Path
    from integrations.windows_provisioning_recovery import WindowsDirectoryAclObservationSource

    class Adapter:
        def open_directory_root(self, root): raise AssertionError("must not open")
        def open_directory_child(self, parent, name, *, final): raise AssertionError("must not open")
        def open_directory_child_readonly(self, parent, name): raise AssertionError("must not open")
        def handle_identity(self, handle): raise AssertionError("must not inspect")
        def handle_is_directory(self, handle): raise AssertionError("must not inspect")
        def handle_is_reparse_point(self, handle): raise AssertionError("must not inspect")
        def read_handle_dacl_sddl(self, handle): raise AssertionError("must not inspect")

    assessor = WindowsProvisioningRecoveryCoordinator(
        FakeSession((), ()),
        expected_identities={"config": "identity"},
        directory_observation_source=WindowsDirectoryAclObservationSource(Adapter()),
    )
    class BadSession(FakeSession):
        def read_events(self): return self.records
        def resource_definitions(self): return {"": "C:/config"}
    bad = WindowsProvisioningRecoveryCoordinator(
        BadSession((), ()), expected_identities={"config": "identity"},
        directory_observation_source=WindowsDirectoryAclObservationSource(Adapter()),
    )
    with pytest.raises(ValueError, match="malformed"):
        bad.assess_directories()
