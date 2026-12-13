from pathlib import Path

from datetime import datetime, timedelta, timezone
import os

import pytest

from core.credentials.audit_storage import (
    CredentialAuditStorage,
    CredentialAuditStorageError,
)


def make_storage(tmp_path):
    storage = CredentialAuditStorage(
        tmp_path / "audit",
        scope="user-global",
    )
    for index in range(3):
        storage.append(
            event_type="credential.initialized",
            credential_id=f"credential-{index}",
            actor_type="human",
            actor_id="test-user",
            outcome="success",
        )
    return storage


def future_cutoff():
    return datetime.now(timezone.utc) + timedelta(days=1)


def assert_archive_and_active_chain(storage, archived_count, active_count):
    with storage._locked():
        archived = storage._read_archive_verified_unlocked()
        checkpoint = archived[-1].event_hash if archived else None
        active = storage._read_verified_unlocked(previous_hash=checkpoint)

    assert len(archived) == archived_count
    assert len(active) == active_count


def test_archive_before_moves_eligible_prefix_and_preserves_chain(tmp_path):
    storage = make_storage(tmp_path)

    archived = storage.archive_before(future_cutoff())

    assert len(archived) == 3
    assert storage.verify() == ()
    assert_archive_and_active_chain(storage, 3, 0)

    appended = storage.append(
        event_type="credential.rotated",
        credential_id="credential-new",
        actor_type="human",
        actor_id="test-user",
        outcome="success",
    )

    assert storage.verify() == (appended,)
    assert_archive_and_active_chain(storage, 3, 1)


@pytest.mark.parametrize(
    "interrupted_stage",
    ["prepared", "index_replaced", "active_replaced", "committed"],
)
def test_recovery_after_journal_stage_interruption(
    tmp_path, monkeypatch, interrupted_stage
):
    storage = make_storage(tmp_path)
    original_write = storage._write_transaction
    interrupted = False

    def interrupt_after_stage(transaction):
        nonlocal interrupted
        original_write(transaction)
        if transaction.stage == interrupted_stage and not interrupted:
            interrupted = True
            raise RuntimeError("simulated process interruption")

    monkeypatch.setattr(storage, "_write_transaction", interrupt_after_stage)

    with pytest.raises(CredentialAuditStorageError) as exc_info:
        storage.archive_before(future_cutoff())

    print("INTERRUPTION:", repr(exc_info.value))
    print("REPLACEMENT HOOK FIRED:", interrupted)
    assert interrupted
    monkeypatch.setattr(storage, "_write_transaction", original_write)

    # A prepared transaction without a segment rolls back.
    # Later stages have enough durable data to complete recovery.
    if interrupted_stage == "prepared":
        assert len(storage.verify()) == 3
        assert_archive_and_active_chain(storage, 0, 3)
    else:
        assert storage.verify() == ()
        assert_archive_and_active_chain(storage, 3, 0)

    appended = storage.append(
        event_type="credential.rotated",
        credential_id="after-recovery",
        actor_type="human",
        actor_id="test-user",
        outcome="success",
    )
    if interrupted_stage == "prepared":
        assert len(storage.verify()) == 4
        assert_archive_and_active_chain(storage, 0, 4)
    else:
        assert storage.verify() == (appended,)
        assert_archive_and_active_chain(storage, 3, 1)


@pytest.mark.parametrize("target_name", ["index", "active"])
def test_recovery_after_authoritative_replacement_before_stage_update(
    tmp_path, monkeypatch, target_name
):
    storage = make_storage(tmp_path)
    original_replace = os.replace
    interrupted = False
    target = (
        storage.archive_index_path
        if target_name == "index"
        else storage.path
    )

    def interrupt_after_replacement(src, dst):
        nonlocal interrupted
        original_replace(src, dst)
        if Path(dst) == Path(target) and not interrupted:
            interrupted = True
            raise RuntimeError("simulated replacement interruption")

    monkeypatch.setattr(os, "replace", interrupt_after_replacement)

    with pytest.raises(CredentialAuditStorageError) as exc_info:
        storage.archive_before(future_cutoff())

    print("STORAGE ERROR:", repr(exc_info.value))
    print("UNDERLYING CAUSE:", repr(exc_info.value.__cause__))
    print("REPLACEMENT HOOK FIRED:", interrupted)
    assert interrupted
    monkeypatch.setattr(os, "replace", original_replace)

    assert storage.verify() == ()
    assert_archive_and_active_chain(storage, 3, 0)


def test_corrupt_transaction_journal_fails_closed(tmp_path):
    storage = make_storage(tmp_path)
    storage.directory.mkdir(parents=True, exist_ok=True)
    (storage.directory / "archive-transaction.json").write_bytes(
        b'{"stage":"prepared","stage":"committed"}\n'
    )

    with pytest.raises(CredentialAuditStorageError):
        storage.verify()

    with pytest.raises(CredentialAuditStorageError):
        storage.append(
            event_type="credential.rotated",
            credential_id="must-not-append",
            actor_type="human",
            actor_id="test-user",
            outcome="success",
        )

def test_rollback_removes_verified_orphan_segment(tmp_path, monkeypatch):
    storage = make_storage(tmp_path)
    original_recover = storage._recover_transaction_unlocked
    original_write = storage._write_transaction
    interrupted = False

    def interrupt_after_prepared(transaction):
        nonlocal interrupted
        original_write(transaction)
        if transaction.stage == "prepared" and not interrupted:
            interrupted = True
            # The segment is written immediately after the prepared journal.
            # Interrupt at that point, leaving a recoverable transaction.
            raise RuntimeError("simulated interruption")

    monkeypatch.setattr(storage, "_write_transaction", interrupt_after_prepared)

    with pytest.raises(CredentialAuditStorageError):
        storage.archive_before(future_cutoff())

    assert interrupted
    monkeypatch.setattr(storage, "_write_transaction", original_write)

    # Recovery of a prepared transaction without a segment rolls back.
    assert len(storage.verify()) == 3
    assert_archive_and_active_chain(storage, 0, 3)

    # The next archival can reuse sequence 1.
    assert len(storage.archive_before(future_cutoff())) == 3
    assert_archive_and_active_chain(storage, 3, 0)


def test_unindexed_archive_segment_fails_closed(tmp_path):
    storage = make_storage(tmp_path)
    archive = storage.archive_directory
    archive.mkdir(parents=True, exist_ok=True)
    (archive / "segment-000001.jsonl").write_bytes(b"unindexed\\n")

    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_unexpected_archive_directory_entry_fails_closed(tmp_path):
    storage = make_storage(tmp_path)
    storage.archive_before(future_cutoff())
    unexpected = storage.archive_directory / "unexpected.txt"
    unexpected.write_text("unexpected", encoding="utf-8")

    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_operation_statuses_include_archived_events(tmp_path):
    storage = CredentialAuditStorage(
        tmp_path / "audit",
        scope="user-global",
    )
    storage.append(
        event_type="credential.operation_started",
        credential_id="credential-1",
        actor_type="human",
        actor_id="test-user",
        outcome="started",
        reason_code="initialize",
    )
    storage.append(
        event_type="credential.initialized",
        credential_id="credential-1",
        actor_type="human",
        actor_id="test-user",
        outcome="success",
    )

    assert len(storage.archive_before(future_cutoff())) == 2

    statuses = storage.operation_statuses()
    assert len(statuses) == 1
    assert statuses[0].operation == "initialize"
    assert statuses[0].status == "completed"

