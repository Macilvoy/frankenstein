import hashlib
import json
import os

import pytest

from integrations.windows_process_supervision import (
    MAX_MANIFEST_BYTES,
    SupervisorManifest,
    SupervisorManifestError,
    WindowsReconnectCapabilityStore,
    WindowsSupervisorManifestStore,
)

DIGEST = "a" * 64


def manifest(**changes):
    values = {
        "execution_id": "exec-1",
        "supervisor_instance_id": "supervisor-1",
        "endpoint_id": "pipe-1",
        "supervisor_pid": 100,
        "supervisor_created_at_ns": 1_000_000,
        "child_pid": 200,
        "child_created_at_ns": 2_000_000,
        "executable_path": r"C:\Program Files\Hermes\hermes.exe",
        "executable_file_id": DIGEST,
        "argv_sha256": DIGEST,
        "working_directory_file_id": DIGEST,
        "output_relative_path": "exec-1/output.redacted",
        "output_limit_bytes": 1_000_000,
        "capture_sequence": 0,
        "task_id": "task-1",
        "attempt_id": "attempt-1",
        "harness_id": "hermes",
        "worker_id": "worker-1",
    }
    values.update(changes)
    return SupervisorManifest(**values)


def test_manifest_round_trip_is_canonical_and_non_secret():
    value = manifest()
    encoded = value.to_json()
    decoded = SupervisorManifest.from_json(encoded)
    assert decoded == value
    assert encoded == decoded.to_json()
    assert b"prompt" not in encoded
    assert b"credential" not in encoded


@pytest.mark.parametrize("path", [
    "../escape.log", r"..\escape.log", r"C:\outside.log",
    "/root/output.log", "exec/../outside.log", "exec//output.log",
])
def test_manifest_rejects_output_path_escape(path):
    with pytest.raises(SupervisorManifestError):
        manifest(output_relative_path=path)


@pytest.mark.parametrize("path", [
    "hermes.exe", r"\relative\hermes.exe", "",
])
def test_manifest_requires_absolute_windows_executable(path):
    with pytest.raises(SupervisorManifestError):
        manifest(executable_path=path)


def test_manifest_rejects_duplicate_json_keys():
    encoded = manifest().to_json().decode()
    duplicated = encoded[:-1] + ',"worker_id":"attacker"}'
    with pytest.raises(SupervisorManifestError, match="duplicate"):
        SupervisorManifest.from_json(duplicated)


def test_manifest_rejects_unknown_or_missing_fields():
    value = json.loads(manifest().to_json())
    value["raw_prompt"] = "must never be persisted"
    with pytest.raises(SupervisorManifestError, match="missing or unknown"):
        SupervisorManifest.from_json(json.dumps(value))
    del value["raw_prompt"]
    del value["worker_id"]
    with pytest.raises(SupervisorManifestError, match="missing or unknown"):
        SupervisorManifest.from_json(json.dumps(value))


@pytest.mark.parametrize("changes", [
    {"supervisor_pid": True},
    {"child_created_at_ns": 0},
    {"capture_sequence": -1},
    {"output_limit_bytes": 0},
    {"argv_sha256": "not-a-digest"},
    {"state": "attached"},
])
def test_manifest_rejects_invalid_identity_and_state(changes):
    with pytest.raises(SupervisorManifestError):
        manifest(**changes)


def test_manifest_rejects_oversized_input():
    with pytest.raises(SupervisorManifestError, match="size limit"):
        SupervisorManifest.from_json(b" " * (MAX_MANIFEST_BYTES + 1))



from integrations.windows_process_supervision import (
    MAX_OUTPUT_READ_BYTES,
    SupervisorRequest,
    protect_reconnect_capability,
    unprotect_reconnect_capability,
)


def request(**changes):
    values = {
        "request_id": "0123456789abcdef0123456789abcdef",
        "execution_id": "exec-1",
        "capability": "A" * 43,
        "operation": "status",
    }
    values.update(changes)
    return SupervisorRequest(**values)


@pytest.mark.parametrize("operation,extra", [
    ("status", {}),
    ("cancel", {}),
    ("ack_terminal", {}),
    ("read_output", {"after_sequence": 0, "max_bytes": 4096}),
])
def test_ipc_request_round_trip(operation, extra):
    value = request(operation=operation, **extra)
    assert SupervisorRequest.from_json(value.to_json()) == value


def test_ipc_capability_is_not_part_of_durable_manifest():
    encoded = manifest().to_json()
    assert b"capability" not in encoded
    assert b"A" * 43 not in encoded


@pytest.mark.parametrize("changes", [
    {"request_id": "not-a-uuid"},
    {"capability": "short"},
    {"operation": "execute"},
    {"operation": "read_output"},
    {"operation": "read_output", "after_sequence": -1, "max_bytes": 10},
    {"operation": "read_output", "after_sequence": 0, "max_bytes": MAX_OUTPUT_READ_BYTES + 1},
    {"operation": "cancel", "after_sequence": 0},
    {"version": 2},
])
def test_ipc_request_rejects_invalid_fields(changes):
    with pytest.raises(SupervisorManifestError):
        request(**changes)


def test_ipc_request_rejects_duplicate_and_unknown_fields():
    encoded = request().to_json().decode()
    with pytest.raises(SupervisorManifestError, match="duplicate"):
        SupervisorRequest.from_json(encoded[:-1] + ',"operation":"cancel"}')
    value = json.loads(encoded)
    value["shell"] = "must not be accepted"
    with pytest.raises(SupervisorManifestError, match="missing or unknown"):
        SupervisorRequest.from_json(json.dumps(value))


def test_ipc_request_rejects_oversized_message():
    with pytest.raises(SupervisorManifestError, match="message-size"):
        SupervisorRequest.from_json(b" " * (1024 * 1024 + 1))



class FakeDpapi:
    @staticmethod
    def CryptProtectData(data, description, entropy, reserved, prompt, flags):
        assert description == "Frankenstein reconnect capability"
        assert reserved is None and prompt is None and flags == 0x1
        mask = bytes(value ^ entropy[index % len(entropy)] for index, value in enumerate(data))
        return hashlib.sha256(entropy).digest() + mask

    @staticmethod
    def CryptUnprotectData(data, entropy, reserved, prompt, flags):
        assert reserved is None and prompt is None and flags == 0x1
        if len(data) < 32 or data[:32] != hashlib.sha256(entropy).digest():
            raise ValueError("execution entropy mismatch")
        payload = data[32:]
        return "test", bytes(value ^ entropy[index % len(entropy)] for index, value in enumerate(payload))


def test_dpapi_capability_round_trip_is_execution_bound():
    capability = bytes(range(32))
    protected = protect_reconnect_capability(
        capability, execution_id="exec-1", win32crypt=FakeDpapi
    )
    assert protected != capability
    assert unprotect_reconnect_capability(
        protected, execution_id="exec-1", win32crypt=FakeDpapi
    ) == capability
    with pytest.raises(SupervisorManifestError, match="unprotect"):
        unprotect_reconnect_capability(
            protected, execution_id="exec-2", win32crypt=FakeDpapi
        )


@pytest.mark.parametrize("capability", [b"", b"x" * 31, b"x" * 33, "not-bytes"])
def test_dpapi_rejects_invalid_plaintext_capability(capability):
    with pytest.raises(SupervisorManifestError, match="32 bytes"):
        protect_reconnect_capability(
            capability, execution_id="exec-1", win32crypt=FakeDpapi
        )


@pytest.mark.parametrize("protected", [b"", b"x" * (64 * 1024 + 1), "not-bytes"])
def test_dpapi_rejects_invalid_protected_blob(protected):
    with pytest.raises(SupervisorManifestError, match="Protected"):
        unprotect_reconnect_capability(
            protected, execution_id="exec-1", win32crypt=FakeDpapi
        )


def test_dpapi_rejects_invalid_execution_binding():
    with pytest.raises(SupervisorManifestError, match="execution_id"):
        protect_reconnect_capability(
            b"x" * 32, execution_id="../other", win32crypt=FakeDpapi
        )



class _StoreHandle:
    def __init__(self, path):
        self.path = path
        self.closed = False
    def close(self):
        self.closed = True


class _StoreAdapter:
    def __init__(self, root):
        self.root = root
        self.root_identity = ("volume", 10)
        self.directory_dacl = "D:P(A;;FA;;;USER)"
        self.file_dacl = "D:AI(A;ID;FA;;;USER)"
        self.expected_file_dacl = "D:P(A;;FA;;;USER)"
        self.files = {}

    def handle_is_directory(self, handle):
        return handle is self.root
    def handle_is_reparse_point(self, handle):
        return False
    def handle_identity(self, handle):
        return self.root_identity
    def read_handle_dacl_sddl(self, handle):
        return self.directory_dacl
    def create_file_child(self, parent, name, *, desired_access):
        assert parent is self.root
        if name in self.files:
            raise FileExistsError(name)
        import tempfile
        fd, path = tempfile.mkstemp()
        os.close(fd)
        self.files[name] = path
        return _StoreHandle(path)
    def enumerate_child_names(self, directory):
        assert directory is self.root
        return tuple(name for name, path in self.files.items() if os.path.exists(path))
    def open_file_child(self, parent, name, *, desired_access):
        assert parent is self.root
        if name not in self.files:
            raise FileNotFoundError(name)
        return _StoreHandle(self.files[name])
    def file_handle_is_reparse_point(self, handle):
        return False
    def file_handle_is_regular(self, handle):
        return True
    def file_handle_identity(self, handle):
        stat = os.stat(handle.path)
        return (stat.st_dev, stat.st_ino)
    def read_file_handle_dacl_sddl(self, handle):
        return self.file_dacl
    def write_file_handle_dacl_sddl(self, handle, sddl):
        assert self.file_handle_is_regular(handle)
        self.file_dacl = sddl
    def file_handle_open_fd(self, handle, flags):
        return os.open(handle.path, flags)


def _capability_store():
    import os
    import tempfile
    root_path = tempfile.mkdtemp()
    root = _StoreHandle(root_path)
    adapter = _StoreAdapter(root)
    from integrations.windows_process_supervision import WindowsReconnectCapabilityStore
    store = WindowsReconnectCapabilityStore(
        adapter, root,
        expected_directory_identity=adapter.root_identity,
        expected_directory_dacl_sddl=adapter.directory_dacl,
        expected_file_dacl_sddl=adapter.expected_file_dacl,
    )
    return store, adapter


def test_capability_store_writes_only_dpapi_blob_and_reads_back_verified_bytes():
    store, adapter = _capability_store()
    capability = bytes(range(32))
    name = store.store("exec-1", capability, win32crypt=FakeDpapi)
    assert name in adapter.files
    with open(adapter.files[name], "rb") as stream:
        assert stream.read() != capability
    assert store.load("exec-1", win32crypt=FakeDpapi) == capability


def test_capability_store_refuses_overwrite_of_existing_execution_file():
    store, _adapter = _capability_store()
    store.store("exec-1", b"x" * 32, win32crypt=FakeDpapi)
    with pytest.raises(FileExistsError):
        store.store("exec-1", b"y" * 32, win32crypt=FakeDpapi)


def test_capability_store_fails_closed_when_directory_dacl_changes():
    store, adapter = _capability_store()
    adapter.directory_dacl = "D:(A;;FA;;;WD)"
    with pytest.raises(SupervisorManifestError, match="DACL"):
        store.store("exec-1", b"x" * 32, win32crypt=FakeDpapi)


def test_capability_store_fails_closed_when_file_dacl_is_not_expected():
    store, adapter = _capability_store()
    adapter.file_dacl = "D:(A;;FA;;;WD)"
    with pytest.raises(SupervisorManifestError, match="file DACL"):
        store.store("exec-1", b"x" * 32, win32crypt=FakeDpapi)


def test_capability_store_rejects_empty_or_missing_blob():
    store, _adapter = _capability_store()
    with pytest.raises(FileNotFoundError):
        store.load("exec-1", win32crypt=FakeDpapi)



@pytest.mark.skipif(os.name != "nt", reason="native Windows DPAPI integration")
def test_native_windows_dpapi_capability_round_trip():
    import win32crypt

    capability = os.urandom(32)
    protected = protect_reconnect_capability(
        capability, execution_id="native-dpapi-test", win32crypt=win32crypt
    )
    assert protected != capability
    assert unprotect_reconnect_capability(
        protected, execution_id="native-dpapi-test", win32crypt=win32crypt
    ) == capability
    with pytest.raises(SupervisorManifestError, match="unprotect"):
        unprotect_reconnect_capability(
            protected, execution_id="different-execution", win32crypt=win32crypt
        )



@pytest.mark.skipif(os.name != "nt", reason="native Windows handle/DACL integration")
def test_native_windows_capability_store_uses_inherited_handle_verified_dacl(tmp_path):
    from integrations.windows_acl_handles import open_directory_anchored
    from integrations.windows_acl_pywin32_handles import PyWin32WindowsHandleAclAdapter

    import win32crypt  # noqa: F401 - require the real DPAPI provider

    adapter = PyWin32WindowsHandleAclAdapter()
    root = open_directory_anchored(tmp_path, adapter)
    probe = None
    try:
        directory_identity = adapter.handle_identity(root)
        directory_dacl = adapter.read_handle_dacl_sddl(root)
        assert adapter.handle_is_directory(root)
        assert not adapter.handle_is_reparse_point(root)
        assert directory_dacl.startswith("D:")

        access = (
            0x80000000 | 0x40000000 | 0x00020000 | 0x00000080 | 0x00100000
        )
        probe = adapter.create_file_child(
            root, "inherited-dacl-probe.tmp", desired_access=access
        )
        assert adapter.file_handle_is_regular(probe)
        assert not adapter.file_handle_is_reparse_point(probe)
        inherited_file_dacl = adapter.read_file_handle_dacl_sddl(probe)
        assert inherited_file_dacl.startswith("D:")
        probe.close()
        probe = None

        store = WindowsReconnectCapabilityStore(
            adapter,
            root,
            expected_directory_identity=directory_identity,
            expected_directory_dacl_sddl=directory_dacl,
            expected_file_dacl_sddl=(
                "D:P" + __import__("re").sub(
                    r";ID;", ";;",
                    inherited_file_dacl[4:]
                    if inherited_file_dacl.startswith("D:AI")
                    else inherited_file_dacl[2:],
                )
            ),
        )
        capability = os.urandom(32)
        store.store("native-store-test", capability)
        assert store.load("native-store-test") == capability
    finally:
        if probe is not None:
            probe.close()
        root.close()



def _manifest_store():
    _cap_store, adapter = _capability_store()
    from integrations.windows_process_supervision import WindowsSupervisorManifestStore
    store = WindowsSupervisorManifestStore(
        adapter, adapter.root,
        expected_directory_identity=adapter.root_identity,
        expected_directory_dacl_sddl=adapter.directory_dacl,
        expected_file_dacl_sddl=adapter.expected_file_dacl,
    )
    return store, adapter


def test_manifest_store_create_once_round_trip_and_non_secret_content():
    store, adapter = _manifest_store()
    value = manifest()
    capability = bytes(range(32))
    name = store.store(value, capability=capability)
    assert name in adapter.files
    with open(adapter.files[name], "rb") as stream:
        payload = stream.read()
    assert b'"hmac_sha256"' in payload
    assert payload != value.to_json()
    assert store.load("exec-1", capability=capability) == value
    with pytest.raises(SupervisorManifestError, match="authentication"):
        store.load("exec-1", capability=b"z" * 32)
    assert b"raw_prompt" not in payload
    assert b"capability" not in payload


def test_manifest_store_refuses_overwrite_for_same_execution():
    store, _adapter = _manifest_store()
    store.store(manifest(), capability=b"x" * 32)
    with pytest.raises(FileExistsError):
        store.store(manifest(state="running"), capability=b"x" * 32)


def test_manifest_store_fails_closed_when_root_or_file_acl_changes():
    store, adapter = _manifest_store()
    adapter.directory_dacl = "D:(A;;FA;;;WD)"
    with pytest.raises(SupervisorManifestError, match="root DACL"):
        store.store(manifest(), capability=b"x" * 32)

    store, adapter = _manifest_store()
    adapter.file_dacl = "D:(A;;FA;;;WD)"
    with pytest.raises(SupervisorManifestError, match="file DACL"):
        store.store(manifest(), capability=b"x" * 32)


def test_manifest_store_rejects_missing_or_wrong_execution_manifest():
    store, _adapter = _manifest_store()
    with pytest.raises(FileNotFoundError):
        store.load("exec-1", capability=b"x" * 32)


def _journal_store():
    _cap_store, adapter = _capability_store()
    from integrations.windows_process_supervision import WindowsSupervisorJournalStore
    store = WindowsSupervisorJournalStore(
        adapter, adapter.root,
        expected_directory_identity=adapter.root_identity,
        expected_directory_dacl_sddl=adapter.directory_dacl,
        expected_file_dacl_sddl=adapter.expected_file_dacl,
    )
    return store, adapter


def test_journal_store_appends_and_verifies_authenticated_transition_chain():
    store, adapter = _journal_store()
    capability = bytes(range(32))
    first = store.append("exec-1", sequence=1, state="starting", capability=capability)
    second = store.append("exec-1", sequence=2, state="running", capability=capability)
    third = store.append("exec-1", sequence=3, state="terminal", capability=capability)
    assert first in adapter.files and second in adapter.files and third in adapter.files
    records = store.verify_through("exec-1", sequence=3, capability=capability)
    assert [record.state for record in records] == ["starting", "running", "terminal"]
    assert [record.sequence for record in records] == [1, 2, 3]


def test_journal_record_digest_returns_authenticated_envelope_digest():
    store, _adapter = _journal_store()
    capability = b"d" * 32
    store.append("exec-1", sequence=1, state="starting", capability=capability)
    store.append("exec-1", sequence=2, state="running", capability=capability)
    record, envelope = store._read("exec-1", 2, capability)

    assert record.sequence == 2
    assert store.record_digest("exec-1", sequence=2, capability=capability) == hashlib.sha256(envelope).hexdigest()


def test_journal_record_digest_rejects_a_broken_authenticated_prefix():
    store, adapter = _journal_store()
    capability = b"d" * 32
    first = store.append("exec-1", sequence=1, state="starting", capability=capability)
    store.append("exec-1", sequence=2, state="running", capability=capability)
    os.unlink(adapter.files[first])

    with pytest.raises(FileNotFoundError):
        store.record_digest("exec-1", sequence=2, capability=capability)


def test_journal_store_rejects_invalid_transition_and_sequence_gap():
    store, _adapter = _journal_store()
    capability = b"x" * 32
    with pytest.raises(SupervisorManifestError, match="first journal"):
        store.append("exec-1", sequence=1, state="running", capability=capability)
    store.append("exec-1", sequence=1, state="starting", capability=capability)
    with pytest.raises(FileNotFoundError):
        store.append("exec-1", sequence=3, state="terminal", capability=capability)
    with pytest.raises(SupervisorManifestError, match="not permitted"):
        store.append("exec-1", sequence=2, state="starting", capability=capability)


def test_journal_append_refuses_to_extend_a_chain_with_a_missing_earlier_record():
    store, adapter = _journal_store()
    capability = b"d" * 32
    first = store.append("exec-1", sequence=1, state="starting", capability=capability)
    store.append("exec-1", sequence=2, state="running", capability=capability)
    os.unlink(adapter.files[first])
    with pytest.raises(FileNotFoundError):
        store.append("exec-1", sequence=3, state="terminal", capability=capability)


def test_journal_store_rejects_wrong_capability_and_tampered_record():
    store, adapter = _journal_store()
    capability = b"x" * 32
    name = store.append("exec-1", sequence=1, state="starting", capability=capability)
    with pytest.raises(SupervisorManifestError, match="authentication"):
        store.verify_through("exec-1", sequence=1, capability=b"y" * 32)
    path = adapter.files[name]
    with open(path, "wb") as stream:
        stream.write(b'{"version":1,"record":"tampered","hmac_sha256":"' + b"0" * 64 + b'"}')
    with pytest.raises(SupervisorManifestError, match="authentication"):
        store.verify_through("exec-1", sequence=1, capability=capability)


def test_journal_store_rejects_chain_predecessor_mismatch():
    store, adapter = _journal_store()
    capability = b"x" * 32
    name = store.append("exec-1", sequence=1, state="starting", capability=capability)
    record, _envelope = store._read("exec-1", 1, capability)
    from integrations.windows_process_supervision import SupervisorJournalRecord
    altered = SupervisorJournalRecord(
        execution_id="exec-1", sequence=1, previous_sha256="f" * 64, state="starting"
    )
    envelope = store._envelope(altered, capability)
    with open(adapter.files[name], "wb") as stream:
        stream.write(envelope)
    with pytest.raises(SupervisorManifestError, match="hash chain"):
        store.verify_through("exec-1", sequence=1, capability=capability)


def test_journal_discovery_enumerates_handle_anchored_records_and_verifies_chain():
    store, _adapter = _journal_store()
    capability = b"d" * 32
    store.append("exec-1", sequence=1, state="starting", capability=capability)
    store.append("exec-1", sequence=2, state="running", capability=capability)
    store.append("exec-1", sequence=3, state="terminal", capability=capability)
    records = store.discover("exec-1", capability=capability)
    assert [record.state for record in records] == ["starting", "running", "terminal"]


def test_journal_discovery_rejects_missing_sequence_and_partial_trailing_record():
    store, adapter = _journal_store()
    capability = b"d" * 32
    first = store.append("exec-1", sequence=1, state="starting", capability=capability)
    second = store.append("exec-1", sequence=2, state="running", capability=capability)
    os.unlink(adapter.files[first])
    with pytest.raises(SupervisorManifestError, match="missing sequence"):
        store.discover("exec-1", capability=capability)

    store, adapter = _journal_store()
    store.append("exec-1", sequence=1, state="starting", capability=capability)
    scope = hashlib.sha256(b"exec-1").hexdigest()
    name = f"journal-{scope}-{2:020d}.json"
    import tempfile
    fd, path = tempfile.mkstemp()
    os.close(fd)
    with open(path, "wb") as stream:
        stream.write(b'{"incomplete":')
    adapter.files[name] = path
    with pytest.raises(SupervisorManifestError):
        store.discover("exec-1", capability=capability)


def test_journal_discovery_ignores_other_execution_records():
    store, _adapter = _journal_store()
    capability = b"d" * 32
    store.append("exec-1", sequence=1, state="starting", capability=capability)
    store.append("exec-2", sequence=1, state="starting", capability=capability)
    records = store.discover("exec-1", capability=capability)
    assert len(records) == 1 and records[0].execution_id == "exec-1"
