import json
import os

import pytest

from core.credentials.audit_storage import (
    CredentialAuditStorage,
    CredentialAuditStorageError,
)


def make_storage(tmp_path):
    return CredentialAuditStorage(tmp_path / "audit", scope="user-global")


def append_event(storage, **overrides):
    values = {
        "event_type": "credential.initialized",
        "credential_id": "openai",
        "actor_type": "human",
        "actor_id": "user-1",
        "outcome": "success",
    }
    values.update(overrides)
    return storage.append(**values)


def test_append_and_verify_single_event(tmp_path):
    storage = make_storage(tmp_path)
    event = append_event(storage)
    verified = storage.verify()
    assert len(verified) == 1
    assert verified[0] == event
    assert event.previous_hash is None


def test_append_builds_hash_chain(tmp_path):
    storage = make_storage(tmp_path)
    first = append_event(storage)
    second = append_event(storage, event_type="credential.revoked")
    assert second.previous_hash == first.event_hash
    assert len(storage.verify()) == 2


def test_events_persist_across_storage_instances(tmp_path):
    first_storage = make_storage(tmp_path)
    first = append_event(first_storage)
    second_storage = make_storage(tmp_path)
    second = append_event(second_storage, event_type="credential.revoked")
    assert second.previous_hash == first.event_hash
    assert len(second_storage.verify()) == 2


def test_tampered_event_is_detected(tmp_path):
    storage = make_storage(tmp_path)
    append_event(storage)
    data = json.loads(storage.path.read_text(encoding="utf-8"))
    data["actor_id"] = "tampered"
    storage.path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_deleted_record_breaks_chain(tmp_path):
    storage = make_storage(tmp_path)
    append_event(storage)
    append_event(storage, event_type="credential.revoked")
    lines = storage.path.read_bytes().splitlines(keepends=True)
    storage.path.write_bytes(lines[1])
    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_incomplete_trailing_record_fails_closed(tmp_path):
    storage = make_storage(tmp_path)
    append_event(storage)
    with storage.path.open("ab") as stream:
        stream.write(b'{"partial":')
    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_empty_records_are_rejected(tmp_path):
    storage = make_storage(tmp_path)
    append_event(storage)
    with storage.path.open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_unknown_fields_are_rejected(tmp_path):
    storage = make_storage(tmp_path)
    append_event(storage)
    data = json.loads(storage.path.read_text(encoding="utf-8"))
    data["secret"] = "must-not-be-stored"
    storage.path.write_text(json.dumps(data) + "\n", encoding="utf-8")
    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_scope_mismatch_is_rejected(tmp_path):
    storage = make_storage(tmp_path)
    append_event(storage)
    project_storage = CredentialAuditStorage(
        tmp_path / "audit", scope="project", owner_id="project-1"
    )
    with pytest.raises(CredentialAuditStorageError):
        project_storage.verify()


def test_owner_mismatch_is_rejected(tmp_path):
    storage = CredentialAuditStorage(
        tmp_path / "project-audit", scope="project", owner_id="project-1"
    )
    with pytest.raises(CredentialAuditStorageError):
        storage.append(
            event_type="credential.initialized",
            credential_id="openai",
            actor_type="human",
            actor_id="user-1",
            outcome="success",
            owner_id="project-2",
        )


def test_invalid_event_is_not_appended(tmp_path):
    storage = make_storage(tmp_path)
    with pytest.raises(CredentialAuditStorageError):
        append_event(storage, event_type="unknown.event")
    assert not storage.path.exists()


def test_corrupt_log_is_not_extended(tmp_path):
    storage = make_storage(tmp_path)
    append_event(storage)
    storage.path.write_bytes(b"corrupt\n")
    original = storage.path.read_bytes()
    with pytest.raises(CredentialAuditStorageError):
        append_event(storage, event_type="credential.revoked")
    assert storage.path.read_bytes() == original


def test_log_and_lock_permissions_are_restricted_on_posix(tmp_path):
    if os.name == "nt":
        pytest.skip("POSIX permission test")
    storage = make_storage(tmp_path)
    append_event(storage)
    assert storage.directory.stat().st_mode & 0o777 == 0o700
    assert storage.path.stat().st_mode & 0o777 == 0o600
    assert storage.lock_path.stat().st_mode & 0o777 == 0o600

def _concurrent_append_worker(directory, worker_id, count):
    storage = CredentialAuditStorage(directory, scope="user-global")
    for index in range(count):
        storage.append(
            event_type="credential.initialized",
            credential_id=f"credential-{worker_id}",
            actor_type="system",
            actor_id=f"worker-{worker_id}",
            outcome="success",
            reason_code=f"event-{index}",
        )


def test_concurrent_process_appends_preserve_chain(tmp_path):
    import multiprocessing

    directory = str(tmp_path / "concurrent-audit")
    context = multiprocessing.get_context("spawn")
    workers = [
        context.Process(
            target=_concurrent_append_worker,
            args=(directory, worker_id, 8),
        )
        for worker_id in range(4)
    ]

    for worker in workers:
        worker.start()

    for worker in workers:
        worker.join(timeout=30)

    for worker in workers:
        if worker.is_alive():
            worker.terminate()
            worker.join()
            pytest.fail("Concurrent audit writer timed out.")
        assert worker.exitcode == 0

    storage = CredentialAuditStorage(directory, scope="user-global")
    events = storage.verify()

    assert len(events) == 32
    assert events[0].previous_hash is None
    assert all(
        current.previous_hash == previous.event_hash
        for previous, current in zip(events, events[1:])
    )


def test_fsync_failure_reports_error_and_log_remains_verifiable(
    tmp_path, monkeypatch
):
    import core.credentials.audit_storage as audit_storage_module

    storage = make_storage(tmp_path)
    original_fsync = audit_storage_module.os.fsync

    def fail_fsync(_fd):
        raise OSError("simulated durability failure")

    monkeypatch.setattr(audit_storage_module.os, "fsync", fail_fsync)

    with pytest.raises(CredentialAuditStorageError):
        append_event(storage)

    monkeypatch.setattr(audit_storage_module.os, "fsync", original_fsync)

    # The append may have reached the filesystem before durability failed.
    # It must remain a complete, verifiable record rather than be silently
    # truncated or rewritten.
    events = storage.verify()
    assert len(events) == 1

    second = append_event(storage, event_type="credential.revoked")
    assert second.previous_hash == events[0].event_hash
    assert len(storage.verify()) == 2

def append_operation(storage, operation, *, outcome=None, terminal_count=1):
    terminal_types = {
        "initialize": "credential.initialized",
        "revoke": "credential.revoked",
        "rotate": "credential.rotated",
        "restore": "credential.restored",
        "delete_provider_entry": "credential.provider_entry_deleted",
        "delete_reference_state": "credential.reference_state_deleted",
    }
    identity = {
        "credential_id": "openai",
        "actor_type": "human",
        "actor_id": "user-1",
        "execution_id": "execution-1",
        "harness_id": "codex",
    }
    storage.append(
        event_type="credential.operation_started",
        outcome="started",
        reason_code=operation,
        **identity,
    )
    if outcome is not None:
        for _ in range(terminal_count):
            storage.append(
                event_type=terminal_types[operation],
                outcome=outcome,
                reason_code=terminal_types[operation].split(".")[-1],
                **identity,
            )


def test_operation_statuses_completed_and_failed(tmp_path):
    storage = make_storage(tmp_path)
    append_operation(storage, "initialize", outcome="success")
    append_operation(storage, "revoke", outcome="failure")

    statuses = storage.operation_statuses()

    assert [item.status for item in statuses] == ["completed", "failed"]
    assert [item.operation for item in statuses] == ["initialize", "revoke"]


def test_operation_statuses_unfinished_is_indeterminate(tmp_path):
    storage = make_storage(tmp_path)
    append_operation(storage, "rotate")

    statuses = storage.operation_statuses()

    assert len(statuses) == 1
    assert statuses[0].status == "indeterminate"
    assert statuses[0].terminal_event_ids == ()


def test_operation_statuses_conflicting_terminals_are_indeterminate(tmp_path):
    storage = make_storage(tmp_path)
    append_operation(
        storage, "rotate", outcome="success", terminal_count=2
    )

    assert storage.operation_statuses()[0].status == "indeterminate"


def test_operation_statuses_do_not_modify_audit_log(tmp_path):
    storage = make_storage(tmp_path)
    append_operation(storage, "initialize", outcome="success")
    before = storage.path.read_bytes()

    storage.operation_statuses()

    assert storage.path.read_bytes() == before


def test_operation_statuses_are_immutable(tmp_path):
    storage = make_storage(tmp_path)
    append_operation(storage, "initialize")

    status = storage.operation_statuses()[0]

    with pytest.raises((AttributeError, TypeError)):
        status.status = "completed"
def test_operation_statuses_match_sequential_same_identity_operations(tmp_path):
    storage = make_storage(tmp_path)

    append_operation(storage, "rotate", outcome="success")
    append_operation(storage, "rotate", outcome="failure")

    statuses = storage.operation_statuses()

    assert [item.status for item in statuses] == [
        "completed",
        "failed",
    ]
    assert statuses[0].start_event_id != statuses[1].start_event_id
    assert statuses[0].terminal_event_ids != statuses[1].terminal_event_ids

def test_operation_statuses_overlapping_operations_are_indeterminate(tmp_path):
    storage = make_storage(tmp_path)

    identity = {
        "credential_id": "openai",
        "actor_type": "human",
        "actor_id": "user-1",
        "execution_id": "execution-1",
        "harness_id": "codex",
    }

    for _ in range(2):
        storage.append(
            event_type="credential.operation_started",
            outcome="started",
            reason_code="rotate",
            **identity,
        )

    for outcome in ("success", "success"):
        storage.append(
            event_type="credential.rotated",
            outcome=outcome,
            reason_code="rotated",
            **identity,
        )

    statuses = storage.operation_statuses()

    assert len(statuses) == 2
    assert all(item.status == "indeterminate" for item in statuses)

def test_operation_statuses_ambiguity_propagates_across_overlapping_sequence(tmp_path):
    storage = make_storage(tmp_path)

    identity = {
        "credential_id": "openai",
        "actor_type": "human",
        "actor_id": "user-1",
        "execution_id": "execution-1",
        "harness_id": "codex",
    }

    def start():
        return storage.append(
            event_type="credential.operation_started",
            outcome="started",
            reason_code="rotate",
            **identity,
        )

    def finish():
        return storage.append(
            event_type="credential.rotated",
            outcome="success",
            reason_code="rotated",
            **identity,
        )

    start()
    start()
    finish()
    start()
    finish()
    finish()

    statuses = storage.operation_statuses()

    assert len(statuses) == 3
    assert all(item.status == "indeterminate" for item in statuses)



def _install_test_archive(storage, archived_count=2):
    from datetime import datetime, timezone

    from core.credentials.archive import create_archive_segment_metadata
    from core.credentials.archive_index import CredentialAuditArchiveIndex

    for index in range(3):
        append_event(
            storage,
            reason_code=f"archive-test-{index}",
        )

    original_lines = storage.path.read_bytes().splitlines(keepends=True)
    events = storage._verify_log_bytes(b"".join(original_lines))

    archived_lines = original_lines[:archived_count]
    active_lines = original_lines[archived_count:]
    archived_events = events[:archived_count]

    storage.archive_directory.mkdir(parents=True)
    segment_bytes = b"".join(archived_lines)

    metadata = create_archive_segment_metadata(
        sequence=1,
        scope=storage.scope,
        owner_id=storage.owner_id,
        created_at=datetime.now(timezone.utc),
        events=archived_events,
        segment_bytes=segment_bytes,
    )

    (storage.archive_directory / "segment-000001.jsonl").write_bytes(
        segment_bytes
    )
    (storage.archive_index_path).write_bytes(
        CredentialAuditArchiveIndex((metadata,)).to_jsonl()
    )
    storage.path.write_bytes(b"".join(active_lines))

    return events


def test_archive_and_active_log_verify_as_one_chain(tmp_path):
    storage = make_storage(tmp_path)
    original = _install_test_archive(storage)

    active = storage.verify()

    assert len(active) == 1
    assert active[0] == original[-1]
    assert active[0].previous_hash == original[-2].event_hash


def test_append_continues_from_archive_checkpoint(tmp_path):
    storage = make_storage(tmp_path)
    original = _install_test_archive(storage, archived_count=3)

    assert storage.verify() == ()

    appended = append_event(storage, event_type="credential.revoked")

    assert appended.previous_hash == original[-1].event_hash
    assert storage.verify() == (appended,)


def test_corrupt_archive_segment_is_rejected(tmp_path):
    storage = make_storage(tmp_path)
    _install_test_archive(storage)

    segment = storage.archive_directory / "segment-000001.jsonl"
    segment.write_bytes(segment.read_bytes().replace(b"initialized", b"tampered"))

    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_missing_archive_segment_is_rejected(tmp_path):
    storage = make_storage(tmp_path)
    _install_test_archive(storage)

    (storage.archive_directory / "segment-000001.jsonl").unlink()

    with pytest.raises(CredentialAuditStorageError):
        storage.verify()


def test_broken_archive_to_active_chain_is_rejected(tmp_path):
    storage = make_storage(tmp_path)
    _install_test_archive(storage)

    other = make_storage(tmp_path / "other")
    unrelated = append_event(other)

    storage.path.write_bytes(
        (other.path.read_bytes())
    )

    with pytest.raises(CredentialAuditStorageError):
        storage.verify()
