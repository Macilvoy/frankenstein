from __future__ import annotations

from pathlib import Path

import pytest

from integrations.windows_acl import WindowsAclError
from integrations.windows_acl_handles import (
    ProvisioningTransactionAuthority,
    WindowsDirectoryIdentity,
    WindowsHandleDirectoryAclBackend,
)
from integrations.windows_service_provisioning import ProvisioningAclPolicy


class Handle:
    def __init__(self):
        self.closed = False
    def close(self):
        self.closed = True


class Adapter:
    def __init__(self):
        self.handle = Handle()
        self.current = "D:P(A;;FA;;;S-1-5-18)"
        self.writes = []
        self.identity = WindowsDirectoryIdentity(7, 42)
        self.directory = True
        self.reparse = False
        self.mismatch = False
        self.mismatch_after_write = False
        self.child_names = []
        self.opened_handles = [self.handle]
        self.reparse_component = None
    def resolve_sid(self, principal):
        return {"SYSTEM": "S-1-5-18", "BUILTIN\\Administrators": "S-1-5-32-544"}[principal]
    def is_directory(self, path): return True
    def is_reparse_point(self, path): return False
    def read_dacl_sddl(self, path): return self.current
    def write_dacl_sddl(self, path, sddl): self.current = sddl; self.writes.append(sddl)
    def open_directory(self, path): return self.handle
    def open_directory_root(self, root): return self.handle
    def open_directory_child(self, parent, name, *, final):
        assert not parent.closed
        self.child_names.append(name)
        child = Handle()
        child.reparse = name == self.reparse_component
        self.opened_handles.append(child)
        return child
    def handle_identity(self, handle): return self.identity
    def handle_is_directory(self, handle): return self.directory
    def handle_is_reparse_point(self, handle):
        return self.reparse or getattr(handle, "reparse", False)
    def read_handle_dacl_sddl(self, handle):
        if self.mismatch:
            self.mismatch = False
            return "D:P(A;;FA;;;S-1-5-19)"
        return self.current
    def write_handle_dacl_sddl(self, handle, sddl):
        self.current = sddl
        self.writes.append(sddl)
        if self.mismatch_after_write:
            self.mismatch = True
            self.mismatch_after_write = False


def make_policy(path):
    return ProvisioningAclPolicy(path, ("SYSTEM", "BUILTIN\\Administrators"), "full-control")


def record(adapter, authority, path):
    return authority.record_created_directory(path, adapter.handle, adapter)


def test_handle_backend_requires_transaction_receipt_and_closes_handle(tmp_path):
    path = tmp_path / "private"
    path.mkdir()
    adapter = Adapter()
    authority = ProvisioningTransactionAuthority("txn-1")
    receipt = record(adapter, authority, path)

    result = WindowsHandleDirectoryAclBackend(adapter).apply(
        make_policy(path), receipt=receipt, transaction=authority
    )

    assert result.startswith("D:P")
    assert adapter.writes == [result]
    assert all(handle.closed for handle in adapter.opened_handles)


def test_handle_backend_rejects_forged_or_other_transaction_receipt(tmp_path):
    path = tmp_path / "private"
    path.mkdir()
    adapter = Adapter()
    authority = ProvisioningTransactionAuthority("txn-1")
    receipt = record(adapter, authority, path)
    other = ProvisioningTransactionAuthority("txn-2")

    with pytest.raises(WindowsAclError, match="not owned"):
        WindowsHandleDirectoryAclBackend(adapter).apply(
            make_policy(path), receipt=receipt, transaction=other
        )
    assert adapter.writes == []
    assert all(handle.closed for handle in adapter.opened_handles)


def test_handle_backend_rejects_changed_directory_identity(tmp_path):
    path = tmp_path / "private"
    path.mkdir()
    adapter = Adapter()
    authority = ProvisioningTransactionAuthority("txn-1")
    receipt = record(adapter, authority, path)
    adapter.identity = WindowsDirectoryIdentity(7, 99)

    with pytest.raises(WindowsAclError, match="not owned"):
        WindowsHandleDirectoryAclBackend(adapter).apply(
            make_policy(path), receipt=receipt, transaction=authority
        )
    assert adapter.writes == []


@pytest.mark.parametrize("directory,reparse", [(False, False), (True, True)])
def test_handle_backend_rejects_non_directory_or_reparse_handle(tmp_path, directory, reparse):
    path = tmp_path / "private"
    path.mkdir()
    adapter = Adapter()
    adapter.directory, adapter.reparse = directory, reparse
    authority = ProvisioningTransactionAuthority("txn-1")
    receipt = record(adapter, authority, path) if directory and not reparse else None
    with pytest.raises(WindowsAclError):
        WindowsHandleDirectoryAclBackend(adapter).apply(
            make_policy(path), receipt=receipt, transaction=authority
        )
    assert adapter.writes == []
    assert adapter.handle.closed


def test_transaction_receipt_is_invalidated_when_transaction_completes(tmp_path):
    path = tmp_path / "private"
    path.mkdir()
    adapter = Adapter()
    authority = ProvisioningTransactionAuthority("txn-1")
    receipt = record(adapter, authority, path)
    authority.complete()
    with pytest.raises(WindowsAclError, match="not owned"):
        WindowsHandleDirectoryAclBackend(adapter).apply(
            make_policy(path), receipt=receipt, transaction=authority
        )
    assert adapter.writes == []


def test_handle_backend_restores_previous_dacl_after_verification_failure(tmp_path):
    path = tmp_path / "private"
    path.mkdir()
    adapter = Adapter()
    authority = ProvisioningTransactionAuthority("txn-1")
    receipt = record(adapter, authority, path)
    adapter.mismatch_after_write = True
    previous = adapter.current

    with pytest.raises(WindowsAclError):
        WindowsHandleDirectoryAclBackend(adapter).apply(
            make_policy(path), receipt=receipt, transaction=authority
        )
    assert adapter.current == previous
    assert adapter.writes[-1] == previous
    assert adapter.handle.closed



def test_handle_backend_walks_each_component_from_open_parent_handle(tmp_path):
    path = tmp_path / "private" / "nested"
    path.mkdir(parents=True)
    adapter = Adapter()
    authority = ProvisioningTransactionAuthority("txn-walk")
    receipt = record(adapter, authority, path)

    WindowsHandleDirectoryAclBackend(adapter).apply(
        make_policy(path), receipt=receipt, transaction=authority
    )

    assert adapter.child_names == list(path.parts[1:])
    assert all(handle.closed for handle in adapter.opened_handles)


def test_handle_backend_rejects_reparse_component_and_closes_all_handles(tmp_path):
    path = tmp_path / "private" / "nested"
    path.mkdir(parents=True)
    adapter = Adapter()
    adapter.reparse_component = "private"
    authority = ProvisioningTransactionAuthority("txn-reparse")
    receipt = record(adapter, authority, path)

    with pytest.raises(WindowsAclError, match="reparse"):
        WindowsHandleDirectoryAclBackend(adapter).apply(
            make_policy(path), receipt=receipt, transaction=authority
        )

    assert adapter.writes == []
    assert all(handle.closed for handle in adapter.opened_handles)


def test_handle_backend_rejects_relative_path_before_opening(tmp_path):
    adapter = Adapter()
    authority = ProvisioningTransactionAuthority("txn-relative")
    with pytest.raises(WindowsAclError, match="absolute"):
        WindowsHandleDirectoryAclBackend(adapter).apply(
            make_policy(Path("relative/private")),
            receipt=None,
            transaction=authority,
        )
    assert adapter.opened_handles == [adapter.handle]
    assert not adapter.handle.closed
