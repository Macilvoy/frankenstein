from __future__ import annotations

from pathlib import Path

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
