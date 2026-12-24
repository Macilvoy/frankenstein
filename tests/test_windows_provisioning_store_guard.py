from __future__ import annotations

from pathlib import Path
import os

import pytest

from integrations.windows_acl import WindowsAclError, compile_protected_directory_dacl
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_provisioning_store_guard import WindowsProvisioningStoreGuard
from integrations.windows_service_provisioning import ProvisioningAclPolicy


class Handle:
    def __init__(self, name="root"):
        self.name = name
        self.closed = False
    def close(self):
        self.closed = True


class Adapter:
    def __init__(self):
        self.handles = []
        self.identity = WindowsDirectoryIdentity(11, 22)
        self.identity_changes = False
        self.directory = True
        self.reparse = False
        self.dacl = ""
        self.children = []
        self.sid_map = {
            "SYSTEM": "S-1-5-18",
            "BUILTIN\\Administrators": "S-1-5-32-544",
            "NT SERVICE\\FrankensteinWorker": "S-1-5-80-12345",
        }
    def resolve_sid(self, principal):
        return self.sid_map[principal]
    def open_directory_root(self, root):
        handle = Handle(root)
        self.handles.append(handle)
        return handle
    def open_directory_child(self, parent, name, *, final):
        assert not parent.closed
        self.children.append(name)
        handle = Handle(name)
        self.handles.append(handle)
        return handle
    def handle_is_directory(self, handle):
        return self.directory
    def handle_is_reparse_point(self, handle):
        return self.reparse
    def handle_identity(self, handle):
        if self.identity_changes:
            self.identity_changes = False
            return WindowsDirectoryIdentity(11, 23)
        return self.identity
    def read_handle_dacl_sddl(self, handle):
        return self.dacl


def policy(path):
    return ProvisioningAclPolicy(
        path,
        ("SYSTEM", "BUILTIN\\Administrators", "NT SERVICE\\FrankensteinWorker"),
        "full-control",
    )


def test_store_guard_accepts_exact_protected_dacl_and_returns_handle_identity(tmp_path):
    target = tmp_path / "Frankenstein" / "runtime"
    target.mkdir(parents=True)
    adapter = Adapter()
    reviewed = policy(target)
    adapter.dacl = compile_protected_directory_dacl(reviewed, adapter).sddl

    result = WindowsProvisioningStoreGuard(adapter).verify(reviewed)

    assert result.path == str(target)
    assert result.identity == adapter.identity
    assert result.expected_dacl_sddl == adapter.dacl
    assert adapter.children == list(target.parts[1:])
    assert all(handle.closed for handle in adapter.handles)


def test_store_guard_rejects_dacl_that_grants_unlisted_access(tmp_path):
    target = tmp_path / "store"
    target.mkdir()
    adapter = Adapter()
    adapter.dacl = "D:P(A;OICI;FA;;;S-1-1-0)"

    with pytest.raises(WindowsAclError, match="DACL"):
        WindowsProvisioningStoreGuard(adapter).verify(policy(target))
    assert all(handle.closed for handle in adapter.handles)


@pytest.mark.parametrize(("directory", "reparse"), [(False, False), (True, True)])
def test_store_guard_rejects_non_directory_or_reparse_handle(tmp_path, directory, reparse):
    target = tmp_path / "store"
    target.mkdir()
    adapter = Adapter()
    adapter.directory, adapter.reparse = directory, reparse

    with pytest.raises(WindowsAclError):
        WindowsProvisioningStoreGuard(adapter).verify(policy(target))
    assert all(handle.closed for handle in adapter.handles)


def test_store_guard_rejects_identity_change_during_dacl_read(tmp_path):
    target = tmp_path / "store"
    target.mkdir()
    adapter = Adapter()
    reviewed = policy(target)
    adapter.dacl = compile_protected_directory_dacl(reviewed, adapter).sddl
    adapter.identity_changes = True

    with pytest.raises(WindowsAclError, match="identity changed"):
        WindowsProvisioningStoreGuard(adapter).verify(reviewed)
    assert all(handle.closed for handle in adapter.handles)


def test_store_guard_rejects_relative_path_and_wrong_rights_profile(tmp_path):
    adapter = Adapter()
    with pytest.raises(WindowsAclError, match="absolute"):
        WindowsProvisioningStoreGuard(adapter).verify(policy(Path("relative/store")))
    with pytest.raises(WindowsAclError, match="full-control"):
        WindowsProvisioningStoreGuard(adapter).verify(
            ProvisioningAclPolicy(tmp_path, ("SYSTEM",), "read-execute")
        )
    assert adapter.handles == []



def test_open_verified_retains_the_verified_directory_handle_until_lease_close(tmp_path):
    target = tmp_path / "store"
    target.mkdir()
    adapter = Adapter()
    reviewed = policy(target)
    adapter.dacl = compile_protected_directory_dacl(reviewed, adapter).sddl

    lease = WindowsProvisioningStoreGuard(adapter).open_verified(reviewed)
    handle = lease.directory_handle

    assert not handle.closed
    assert lease.attestation.identity == adapter.identity
    assert lease.attestation.path == str(target)
    assert handle is adapter.handles[-1]

    lease.close()
    lease.close()
    assert handle.closed
    with pytest.raises(WindowsAclError, match="closed"):
        _ = lease.directory_handle


def test_open_verified_context_manager_closes_handle_on_exit(tmp_path):
    target = tmp_path / "store"
    target.mkdir()
    adapter = Adapter()
    reviewed = policy(target)
    adapter.dacl = compile_protected_directory_dacl(reviewed, adapter).sddl

    with WindowsProvisioningStoreGuard(adapter).open_verified(reviewed) as lease:
        handle = lease.directory_handle
        assert not handle.closed

    assert handle.closed



class FileAdapter(Adapter):
    def __init__(self):
        super().__init__()
        self.file_handles = []
        self.file_regular = True
        self.file_reparse = False
        self.file_dacl = ""
        self.file_identity_changes = False

    def open_file_child(self, parent, name, *, desired_access):
        assert not parent.closed
        expected = (
            0x00020000 | 0x80 | 0x00100000 | 0x1 | 0x2
            if name == "provisioning.lock"
            else 0x00020000 | 0x80 | 0x00100000 | 0x1 | 0x4
        )
        assert desired_access == expected
        handle = Handle(name)
        self.file_handles.append(handle)
        return handle

    def file_handle_is_regular(self, handle):
        return self.file_regular

    def file_handle_is_reparse_point(self, handle):
        return self.file_reparse

    def file_handle_identity(self, handle):
        if self.file_identity_changes:
            self.file_identity_changes = False
            return WindowsDirectoryIdentity(11, 23)
        return self.identity

    def file_handle_open_fd(self, handle, flags):
        assert handle in self.file_handles
        return 123

    def read_file_handle_dacl_sddl(self, handle):
        return self.file_dacl


def make_file_store(tmp_path):
    target = tmp_path / "store"
    target.mkdir()
    adapter = FileAdapter()
    reviewed = policy(target)
    adapter.dacl = compile_protected_directory_dacl(reviewed, adapter).sddl
    adapter.file_dacl = adapter.dacl.replace(";OICI;", ";;")
    lease = WindowsProvisioningStoreGuard(adapter).open_verified(reviewed)
    return adapter, lease


def test_store_lease_opens_only_reviewed_files_relative_to_retained_directory(tmp_path):
    adapter, lease = make_file_store(tmp_path)
    lock = lease.open_file("provisioning.lock")
    journal = lease.open_file("provisioning.jsonl")

    assert lease.file_handles == ("provisioning.lock", "provisioning.jsonl")
    assert not lock.closed and not journal.closed
    with pytest.raises(WindowsAclError, match="reviewed"):
        lease.open_file("other.txt")
    with pytest.raises(WindowsAclError, match="already open"):
        lease.open_file("provisioning.lock")

    lease.close()
    assert lock.closed and journal.closed
    assert adapter.handles[-1].closed


@pytest.mark.parametrize(
    ("regular", "reparse", "bad_dacl", "identity_change", "message"),
    [
        (False, False, False, False, "regular file"),
        (True, True, False, False, "reparse point"),
        (True, False, True, False, "file DACL"),
        (True, False, False, True, "identity changed"),
    ],
)
def test_store_lease_rejects_unsafe_file_handles(
    tmp_path, regular, reparse, bad_dacl, identity_change, message
):
    adapter, lease = make_file_store(tmp_path)
    adapter.file_regular = regular
    adapter.file_reparse = reparse
    adapter.file_identity_changes = identity_change
    if bad_dacl:
        adapter.file_dacl = "D:P(A;;FA;;;S-1-1-0)"

    with pytest.raises(WindowsAclError, match=message):
        lease.open_file("provisioning.jsonl")
    assert adapter.file_handles[-1].closed
    lease.close()


def test_store_lease_closes_open_files_before_directory_handle(tmp_path):
    adapter, lease = make_file_store(tmp_path)
    file_handle = lease.open_file("provisioning.lock")
    directory_handle = lease.directory_handle

    lease.close()

    assert file_handle.closed
    assert directory_handle.closed
    with pytest.raises(WindowsAclError, match="closed"):
        lease.open_file("provisioning.jsonl")



def test_store_lease_does_not_create_a_missing_file(tmp_path):
    adapter, lease = make_file_store(tmp_path)

    def missing_file(parent, name, *, desired_access):
        raise FileNotFoundError(name)

    adapter.open_file_child = missing_file
    with pytest.raises(WindowsAclError, match="safely opened"):
        lease.open_file("provisioning.jsonl")
    assert lease.file_handles == ()
    lease.close()


def test_store_lease_creates_descriptors_only_for_verified_open_files(tmp_path):
    adapter, lease = make_file_store(tmp_path)
    with pytest.raises(WindowsAclError, match="not open"):
        lease.open_file_descriptor("provisioning.lock", 0)
    lease.open_file("provisioning.lock")
    assert lease.open_file_descriptor("provisioning.lock", os.O_RDWR) == 123
    lease.close()


def test_store_lease_rejects_descriptor_modes_outside_file_role(tmp_path):
    adapter, lease = make_file_store(tmp_path)
    lease.open_file("provisioning.lock")
    lease.open_file("provisioning.jsonl")
    with pytest.raises(WindowsAclError, match="Descriptor access"):
        lease.open_file_descriptor("provisioning.lock", 0)
    with pytest.raises(WindowsAclError, match="Descriptor access"):
        lease.open_file_descriptor("provisioning.jsonl", 2)
    lease.close()


def test_store_lease_file_open_failure_closes_directory_lease(tmp_path):
    target = tmp_path / "store"
    target.mkdir()
    adapter = FileAdapter()
    reviewed = policy(target)
    adapter.dacl = compile_protected_directory_dacl(reviewed, adapter).sddl
    lease = WindowsProvisioningStoreGuard(adapter).open_verified(reviewed)
    with pytest.raises(WindowsAclError, match="file DACL"):
        lease.open_file("provisioning.lock")
    directory = adapter.handles[-1]
    lease.close()
    assert adapter.file_handles[-1].closed
    assert directory.closed
