import json
import multiprocessing
import os
from pathlib import Path

import pytest

from core.credentials.state import (
    CredentialIdentity,
    CredentialLifecycleRecord,
    CredentialLifecycleStorage,
    CredentialStateError,
)


def make_storage(tmp_path, scope="user-global", owner_id=None):
    return CredentialLifecycleStorage(
        tmp_path / "credentials",
        permitted_scope=scope,
        owner_id=owner_id,
    )


def test_identity_scope_ownership():
    identity = CredentialIdentity("project", "openai", "project-a")
    assert identity.to_document()["owner_id"] == "project-a"

    with pytest.raises(CredentialStateError):
        CredentialIdentity("project", "openai")

    with pytest.raises(CredentialStateError):
        CredentialIdentity("user-global", "openai", "project-a")


def test_storage_starts_empty(tmp_path):
    storage = make_storage(tmp_path)
    assert storage.load() == ()


def test_create_and_read_lifecycle_record(tmp_path):
    storage = make_storage(tmp_path)
    identity = CredentialIdentity("user-global", "openai")

    record = storage.update(
        identity, status="active", operation="created"
    )

    assert record.revision == 1
    assert record.status == "active"
    assert storage.get(identity) == record


def test_revoke_persists_across_storage_instances(tmp_path):
    identity = CredentialIdentity("user-global", "openai")
    first = make_storage(tmp_path)
    first.update(identity, status="active", operation="created")
    first.update(identity, status="revoked", operation="revoked")

    second = make_storage(tmp_path)
    record = second.get(identity)

    assert record is not None
    assert record.status == "revoked"


def test_revision_increments(tmp_path):
    storage = make_storage(tmp_path)
    identity = CredentialIdentity("user-global", "openai")

    first = storage.update(identity, status="active", operation="created")
    second = storage.update(identity, status="revoked", operation="revoked")

    assert second.revision == first.revision + 1


def test_project_storage_isolated_by_owner(tmp_path):
    identity_a = CredentialIdentity("project", "openai", "project-a")
    identity_b = CredentialIdentity("project", "openai", "project-b")

    storage_a = make_storage(tmp_path, "project", "project-a")
    storage_b = CredentialLifecycleStorage(
        tmp_path / "project-b" / "credentials",
        permitted_scope="project",
        owner_id="project-b",
    )

    storage_a.update(identity_a, status="active", operation="created")
    storage_a.update(identity_a, status="revoked", operation="revoked")

    assert storage_b.get(identity_b) is None
    with pytest.raises(CredentialStateError):
        storage_a.get(identity_b)


def test_storage_rejects_wrong_scope(tmp_path):
    storage = make_storage(tmp_path)
    identity = CredentialIdentity("project", "openai", "project-a")

    with pytest.raises(CredentialStateError):
        storage.get(identity)


def test_delete_reference_state_does_not_affect_provider(tmp_path):
    storage = make_storage(tmp_path)
    identity = CredentialIdentity("user-global", "openai")

    storage.update(identity, status="active", operation="created")
    storage.update(identity, status="revoked", operation="revoked")

    assert storage.delete_reference_state(identity) is True
    assert storage.delete_reference_state(identity) is False
    assert storage.get(identity) is None


def test_corrupt_state_fails_closed(tmp_path):
    storage = make_storage(tmp_path)
    storage.directory.mkdir(parents=True)
    storage.path.write_text("{broken", encoding="utf-8")

    with pytest.raises(CredentialStateError):
        storage.load()


def test_duplicate_json_keys_fail_closed(tmp_path):
    storage = make_storage(tmp_path)
    storage.directory.mkdir(parents=True)
    storage.path.write_text(
        '{"schema_version":1,"schema_version":1,"records":[]}',
        encoding="utf-8",
    )

    with pytest.raises(CredentialStateError):
        storage.load()


def test_unsupported_schema_fails_closed(tmp_path):
    storage = make_storage(tmp_path)
    storage.directory.mkdir(parents=True)
    storage.path.write_text(
        json.dumps({"schema_version": 999, "records": []}),
        encoding="utf-8",
    )

    with pytest.raises(CredentialStateError):
        storage.load()


def test_state_file_symlink_rejected(tmp_path):
    storage = make_storage(tmp_path)
    storage.directory.mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text(
        json.dumps({"schema_version": 1, "records": []}),
        encoding="utf-8",
    )
    try:
        storage.path.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable.")

    with pytest.raises(CredentialStateError):
        storage.load()


def test_invalid_timestamp_rejected():
    identity = CredentialIdentity("user-global", "openai")

    with pytest.raises(CredentialStateError):
        CredentialLifecycleRecord(
            identity=identity,
            updated_at="2030-01-01T00:00:00",
        )


@pytest.mark.parametrize(
    "status,operation",
    [
        ("active", "revoked"),
        ("revoked", "created"),
        ("active", "rotated"),
        ("active", "restored"),
    ],
)
def test_invalid_status_operation_pairs_rejected(tmp_path, status, operation):
    storage = make_storage(tmp_path)
    identity = CredentialIdentity("user-global", "openai")

    with pytest.raises(CredentialStateError):
        storage.update(identity, status=status, operation=operation)


def test_rotation_requires_revocation_barrier(tmp_path):
    storage = make_storage(tmp_path)
    identity = CredentialIdentity("user-global", "openai")

    storage.update(identity, status="active", operation="created")

    with pytest.raises(CredentialStateError):
        storage.update(
            identity,
            status="active",
            operation="rotated",
            rotated_at="2030-01-01T00:00:00Z",
        )

    revoked = storage.update(
        identity, status="revoked", operation="revoked"
    )
    assert revoked.status == "revoked"

    rotated = storage.update(
        identity,
        status="active",
        operation="rotated",
        rotated_at="2030-01-01T00:00:00Z",
    )
    assert rotated.status == "active"
    assert rotated.last_operation == "rotated"
    assert rotated.last_rotated_at == "2030-01-01T00:00:00Z"
    assert rotated.revision == revoked.revision + 1


@pytest.mark.parametrize(
    "status,operation",
    [
        ("active", "revoked"),
        ("revoked", "created"),
        ("revoked", "rotated"),
        ("revoked", "restored"),
    ],
)
def test_persisted_inconsistent_status_operation_fails_closed(
    tmp_path, status, operation
):
    storage = make_storage(tmp_path)
    storage.directory.mkdir(parents=True)
    document = {
        "schema_version": 1,
        "records": [{
            "identity": {
                "scope": "user-global",
                "owner_id": None,
                "credential_id": "openai",
            },
            "status": status,
            "revision": 1,
            "updated_at": "2030-01-01T00:00:00Z",
            "last_rotated_at": None,
            "last_operation": operation,
        }],
    }
    storage.path.write_text(
        json.dumps(document), encoding="utf-8"
    )

    with pytest.raises(CredentialStateError):
        storage.load()


def test_lock_file_symlink_rejected(tmp_path):
    storage = make_storage(tmp_path)
    storage.directory.mkdir(parents=True)
    outside = tmp_path / "outside.lock"
    outside.write_bytes(b"lock")
    try:
        storage.lock_path.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("Symlink creation is unavailable.")

    with pytest.raises(CredentialStateError):
        storage.load()

@pytest.mark.skipif(os.name != "nt", reason="Windows ACL verification only.")
def test_windows_storage_acl_is_protected_and_restricted(tmp_path):
    import ctypes
    from ctypes import wintypes

    storage = make_storage(tmp_path)
    identity = CredentialIdentity("user-global", "openai")
    storage.update(identity, status="active", operation="created")

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    get_security = advapi32.GetNamedSecurityInfoW
    get_security.restype = wintypes.DWORD

    get_control = advapi32.GetSecurityDescriptorControl
    get_control.restype = wintypes.BOOL

    get_dacl = advapi32.GetSecurityDescriptorDacl
    get_dacl.restype = wintypes.BOOL

    get_acl_info = advapi32.GetAclInformation
    get_acl_info.restype = wintypes.BOOL

    get_ace = advapi32.GetAce
    get_ace.restype = wintypes.BOOL

    sid_to_string = advapi32.ConvertSidToStringSidW
    sid_to_string.restype = wintypes.BOOL

    local_free = kernel32.LocalFree
    local_free.restype = ctypes.c_void_p

    class AclSizeInformation(ctypes.Structure):
        _fields_ = [
            ("AceCount", wintypes.DWORD),
            ("AclBytesInUse", wintypes.DWORD),
            ("AclBytesFree", wintypes.DWORD),
        ]

    def inspect_acl(target):
        descriptor = ctypes.c_void_p()
        dacl = ctypes.c_void_p()

        # SE_FILE_OBJECT, DACL_SECURITY_INFORMATION
        result = get_security(
            str(target),
            1,
            0x00000004,
            None,
            None,
            ctypes.byref(dacl),
            None,
            ctypes.byref(descriptor),
        )
        assert result == 0, f"GetNamedSecurityInfoW failed: {result}"

        try:
            control = wintypes.WORD()
            revision = wintypes.DWORD()
            assert get_control(
                descriptor,
                ctypes.byref(control),
                ctypes.byref(revision),
            )
            assert control.value & 0x1000, "DACL inheritance is not disabled."

            present = wintypes.BOOL()
            defaulted = wintypes.BOOL()
            assert get_dacl(
                descriptor,
                ctypes.byref(present),
                ctypes.byref(dacl),
                ctypes.byref(defaulted),
            )
            assert present.value and dacl.value

            info = AclSizeInformation()
            assert get_acl_info(
                dacl,
                ctypes.byref(info),
                ctypes.sizeof(info),
                2,
            )
            assert info.AceCount == 2

            trustees = set()
            for index in range(info.AceCount):
                ace = ctypes.c_void_p()
                assert get_ace(dacl, index, ctypes.byref(ace))

                ace_type = ctypes.cast(
                    ace, ctypes.POINTER(ctypes.c_ubyte)
                ).contents.value
                assert ace_type == 0, "Unexpected non-allow ACE."

                sid = ctypes.c_void_p(ace.value + 8)
                sid_text = wintypes.LPWSTR()
                assert sid_to_string(sid, ctypes.byref(sid_text))
                try:
                    trustees.add(sid_text.value)
                finally:
                    local_free(ctypes.cast(sid_text, ctypes.c_void_p))

            assert trustees == {"S-1-5-18", "S-1-3-4"}
        finally:
            local_free(descriptor)

    with storage.transaction():
        pass

    for target in (
        storage.directory,
        storage.path,
        storage.lock_path,
        storage.transaction_lock_path,
    ):
        inspect_acl(target)

def _transaction_lock_holder(directory, acquired, release):
    storage = CredentialLifecycleStorage(
        directory,
        permitted_scope="user-global",
    )
    with storage.transaction():
        acquired.set()
        release.wait(10)


def _transaction_lock_waiter(directory, acquired):
    storage = CredentialLifecycleStorage(
        directory,
        permitted_scope="user-global",
    )
    with storage.transaction():
        acquired.set()


def _transaction_lock_crash_holder(directory, acquired):
    import os

    storage = CredentialLifecycleStorage(
        directory,
        permitted_scope="user-global",
    )
    with storage.transaction():
        acquired.set()
        os._exit(0)


def test_transaction_lock_serializes_processes(tmp_path):
    context = multiprocessing.get_context("spawn")
    directory = str(tmp_path / "credentials")

    first_acquired = context.Event()
    release_first = context.Event()
    second_acquired = context.Event()

    first = context.Process(
        target=_transaction_lock_holder,
        args=(directory, first_acquired, release_first),
    )
    second = context.Process(
        target=_transaction_lock_waiter,
        args=(directory, second_acquired),
    )

    first.start()
    try:
        assert first_acquired.wait(5), "First process did not acquire the lock."

        second.start()
        assert not second_acquired.wait(0.5), (
            "Second process entered while the first held the transaction lock."
        )

        release_first.set()
        assert second_acquired.wait(10), (
            "Second process did not acquire the lock after release."
        )
    finally:
        release_first.set()
        first.join(5)
        if first.is_alive():
            first.terminate()
            first.join(5)
        if second.pid is not None:
            second.join(5)
            if second.is_alive():
                second.terminate()
                second.join(5)

    assert first.exitcode == 0
    assert second.exitcode == 0


def test_transaction_lock_released_after_process_crash(tmp_path):
    context = multiprocessing.get_context("spawn")
    directory = str(tmp_path / "credentials")

    crashed_process_acquired = context.Event()
    next_process_acquired = context.Event()

    crashed = context.Process(
        target=_transaction_lock_crash_holder,
        args=(directory, crashed_process_acquired),
    )
    next_process = context.Process(
        target=_transaction_lock_waiter,
        args=(directory, next_process_acquired),
    )

    crashed.start()
    crashed.join(5)

    assert crashed_process_acquired.is_set(), (
        "Crash-test process did not acquire the transaction lock."
    )
    assert not crashed.is_alive(), "Crash-test process did not exit."
    assert crashed.exitcode == 0

    next_process.start()
    try:
        assert next_process_acquired.wait(10), (
            "Transaction lock remained unavailable after process exit."
        )
    finally:
        next_process.join(5)
        if next_process.is_alive():
            next_process.terminate()
            next_process.join(5)

    assert next_process.exitcode == 0

