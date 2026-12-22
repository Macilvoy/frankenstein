from __future__ import annotations

import json
import os

import pytest

from integrations.windows_provisioning_journal import (
    WindowsProvisioningJournal,
    WindowsProvisioningJournalError,
)


class _TestStoreLease:
    def __init__(self, directory):
        self.directory = directory
        self._opened = set()

    @property
    def file_handles(self):
        return tuple(self._opened)

    def open_file(self, name):
        assert name in {"provisioning.lock", "provisioning.jsonl"}
        path = self.directory / name
        assert path.is_file()
        self._opened.add(name)
        return path

    def open_file_descriptor(self, name, flags):
        assert name in self._opened
        return os.open(
            self.directory / name,
            flags | getattr(os, "O_BINARY", 0),
        )


def journal(tmp_path):
    directory = tmp_path / "journal"
    directory.mkdir()
    if os.name == "nt":
        (directory / "provisioning.lock").touch()
        (directory / "provisioning.jsonl").touch()
        return WindowsProvisioningJournal(
            directory, "tx-001", store_lease=_TestStoreLease(directory)
        )
    return WindowsProvisioningJournal(directory, "tx-001")


def test_journal_records_hash_chained_intent_and_verified_commit(tmp_path):
    log = journal(tmp_path)
    log.append("started")
    log.append("resource_intent", resource_id="config", previous_value="old", desired_value="new", resource_definition=str((tmp_path / "config").resolve()))
    log.append("resource_applied", resource_id="config")
    log.append("resource_verified", resource_id="config", observed_value="new")
    log.append("committed")

    records = log.read()
    assert [item["event"] for item in records] == [
        "started", "resource_intent", "resource_applied", "resource_verified", "committed"
    ]
    assert records[-1]["sequence"] == 5
    assert records[-1]["previous_hash"] == records[-2]["event_hash"]
    assert log.resource_definitions() == {"config": str((tmp_path / "config").resolve())}


def test_commit_rejected_until_every_resource_is_verified(tmp_path):
    log = journal(tmp_path)
    log.append("started")
    log.append("resource_intent", resource_id="config", previous_value="old", desired_value="new")
    with pytest.raises(WindowsProvisioningJournalError, match="unverified"):
        log.append("committed")


@pytest.mark.parametrize(
    ("observed", "expected"),
    [
        ("new", "restore_previous_value"),
        ("old", "already_at_previous_value"),
        ("other", "unexpected_state_manual_reconciliation"),
    ],
)
def test_recovery_plan_compares_live_state_before_proposing_restore(tmp_path, observed, expected):
    log = journal(tmp_path)
    log.append("started")
    log.append("resource_intent", resource_id="config", previous_value="old", desired_value="new")
    log.append("resource_applied", resource_id="config")
    plan = log.recovery_plan({"config": observed})
    assert len(plan) == 1
    assert plan[0].action == expected
    assert plan[0].previous_value == "old"
    assert log.read()[-1]["event"] == "resource_applied"


def test_recovery_plan_requires_manual_reconciliation_for_missing_observation(tmp_path):
    log = journal(tmp_path)
    log.append("started")
    log.append("resource_intent", resource_id="config", previous_value="old", desired_value="new")
    assert log.recovery_plan({})[0].action == "intent_without_apply_record_manual_reconciliation"


def test_journal_rejects_corrupt_hash_chain_and_incomplete_tail(tmp_path):
    log = journal(tmp_path)
    log.append("started")
    raw = log.path.read_bytes()
    item = json.loads(raw)
    item["event"] = "committed"
    log.path.write_text(json.dumps(item) + "\n", encoding="utf-8")
    with pytest.raises(WindowsProvisioningJournalError, match="integrity"):
        log.read()

    log.path.write_bytes(b'{"incomplete":')
    with pytest.raises(WindowsProvisioningJournalError, match="incomplete"):
        log.read()


@pytest.mark.skipif(os.name == "nt", reason="Windows journal access is lease-only; directory reparse checks belong to the handle guard.")
def test_journal_rejects_symlinked_directory(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation unavailable.")
    log = WindowsProvisioningJournal(link, "tx-001")
    with pytest.raises(WindowsProvisioningJournalError, match="symlink"):
        log.read()


def test_terminal_transaction_rejects_further_events(tmp_path):
    log = journal(tmp_path)
    log.append("started")
    log.append("rolled_back")
    with pytest.raises(WindowsProvisioningJournalError, match="terminal"):
        log.append("resource_intent", resource_id="config", previous_value="old", desired_value="new")


def test_recovery_requires_manual_reconciliation_if_apply_event_was_not_durable(tmp_path):
    log = journal(tmp_path)
    log.append("started")
    log.append("resource_intent", resource_id="config", previous_value="old", desired_value="new")
    plan = log.recovery_plan({"config": "new"})
    assert plan[0].action == "intent_without_apply_record_manual_reconciliation"


def test_commit_rejected_after_resource_has_been_restored(tmp_path):
    log = journal(tmp_path)
    log.append("started")
    log.append("resource_intent", resource_id="config", previous_value="old", desired_value="new")
    log.append("resource_applied", resource_id="config")
    log.append("resource_verified", resource_id="config", observed_value="new")
    log.append("resource_restored", resource_id="config", observed_value="old")
    with pytest.raises(WindowsProvisioningJournalError, match="unverified"):
        log.append("committed")


def test_windows_journal_fails_closed_without_verified_store_lease(tmp_path, monkeypatch):
    import integrations.windows_provisioning_journal as journal_module

    directory = tmp_path / "journal"
    directory.mkdir()
    (directory / "provisioning.lock").touch()
    (directory / "provisioning.jsonl").touch()
    log = WindowsProvisioningJournal(directory, "tx-001")
    monkeypatch.setattr(journal_module.os, "name", "nt")
    with pytest.raises(WindowsProvisioningJournalError, match="verified provisioning-store lease"):
        log.read()


def test_verified_store_factory_owns_lease_until_journal_close(tmp_path):
    from types import SimpleNamespace

    directory = tmp_path / "journal"
    directory.mkdir()

    class Lease:
        def __init__(self):
            self.attestation = SimpleNamespace(path=str(directory))
            self.closed = False

        def close(self):
            self.closed = True

    lease = Lease()
    class Guard:
        def open_verified(self, policy):
            assert policy.path == directory
            return lease

    policy = SimpleNamespace(path=directory)
    log = WindowsProvisioningJournal.open_verified_store(
        directory, "tx-owned", guard=Guard(), policy=policy
    )
    assert log.store_lease is lease
    assert not lease.closed

    log.close()
    log.close()
    assert lease.closed
    with pytest.raises(WindowsProvisioningJournalError, match="session is closed"):
        log.read()


def test_verified_store_factory_closes_lease_if_attestation_mismatches(tmp_path):
    from types import SimpleNamespace

    directory = tmp_path / "journal"
    other = tmp_path / "other"
    directory.mkdir()
    other.mkdir()

    class Lease:
        attestation = SimpleNamespace(path=str(other))
        closed = False

        def close(self):
            self.closed = True

    lease = Lease()
    class Guard:
        def open_verified(self, policy):
            return lease

    with pytest.raises(WindowsProvisioningJournalError, match="different directory"):
        WindowsProvisioningJournal.open_verified_store(
            directory, "tx-mismatch", guard=Guard(),
            policy=SimpleNamespace(path=directory),
        )
    assert lease.closed


def test_verified_store_factory_closes_lease_if_journal_construction_fails(tmp_path):
    from types import SimpleNamespace

    directory = tmp_path / "journal"
    directory.mkdir()

    class Lease:
        attestation = SimpleNamespace(path=str(directory))
        closed = False

        def close(self):
            self.closed = True

    lease = Lease()
    class Guard:
        def open_verified(self, policy):
            return lease

    with pytest.raises(WindowsProvisioningJournalError, match="transaction ID"):
        WindowsProvisioningJournal.open_verified_store(
            directory, " ", guard=Guard(),
            policy=SimpleNamespace(path=directory),
        )
    assert lease.closed


def test_recovery_snapshot_returns_events_and_actions_from_one_read(tmp_path):
    log = journal(tmp_path)
    log.append("started")
    log.append(
        "resource_intent", resource_id="config",
        previous_value="old", desired_value="new",
    )
    log.append("resource_applied", resource_id="config")

    records, actions = log.recovery_snapshot({"config": "new"})

    assert len(records) == 3
    assert records[-1]["event"] == "resource_applied"
    assert len(actions) == 1
    assert actions[0].resource_id == "config"
    assert actions[0].action == "restore_previous_value"
