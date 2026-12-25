from __future__ import annotations

from pathlib import Path

import os
import pytest

from integrations.windows_acl import WindowsAclError
from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_process_supervision_root import (
    WindowsSupervisionRootAttestation,
    WindowsSupervisionRootAttestationStore,
    WindowsSupervisionRootProvisioner,
)
from integrations.windows_service_provisioning import ProvisioningAclPolicy


class Handle:
    def __init__(self, identity):
        self.identity = identity
        self.closed = False

    def close(self):
        self.closed = True


class Adapter:
    def __init__(self):
        self.parent = Handle(WindowsDirectoryIdentity(1, 10))
        self.parent_dacl = "D:P(A;;FA;;;S-1-5-18)"
        self.child = Handle(WindowsDirectoryIdentity(1, 11))
        self.dacl = "D:P(A;;FA;;;S-1-5-18)"
        self.writes = []
        self.created = []
        self.child_directory = True
        self.child_reparse = False
        self.parent_identity = self.parent.identity
        self.dacl_mismatch = False
        self.file_dacls = {}

    def resolve_sid(self, principal):
        return {"SYSTEM": "S-1-5-18", "BUILTIN\\Administrators": "S-1-5-32-544"}[principal]

    def handle_is_directory(self, handle):
        return True if handle is self.parent else self.child_directory

    def handle_is_reparse_point(self, handle):
        return False if handle is self.parent else self.child_reparse

    def handle_identity(self, handle):
        if handle is self.parent:
            return self.parent_identity
        return handle.identity

    def create_directory_child(self, parent, name, *, desired_access):
        assert parent is self.parent
        self.created.append((name, desired_access))
        return self.child

    def open_directory_child(self, parent, name, *, final):
        assert parent is self.parent
        assert final is True
        return self.child

    def write_handle_dacl_sddl(self, handle, sddl):
        if handle is self.child:
            self.dacl = sddl
            self.writes.append(sddl)
        else:
            handle.dacl = sddl
            if hasattr(handle, "path"):
                self.file_dacls[handle.path] = sddl

    def read_handle_dacl_sddl(self, handle):
        if handle is self.parent:
            return self.parent_dacl
        assert handle is self.child
        if self.dacl_mismatch:
            return "D:P(A;;FA;;;S-1-5-19)"
        return self.dacl

    def create_file_child(self, parent, name, *, desired_access):
        path = parent.path / name
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
        handle = Handle(WindowsDirectoryIdentity(1, path.stat().st_ino))
        handle.path = path
        handle.dacl = self.dacl
        self.file_dacls[path] = self.dacl
        return handle

    def open_file_child(self, parent, name, *, desired_access):
        path = parent.path / name
        handle = Handle(WindowsDirectoryIdentity(1, path.stat().st_ino))
        handle.path = path
        handle.dacl = self.file_dacls.get(path, self.dacl)
        return handle

    def file_handle_is_reparse_point(self, handle):
        return False

    def file_handle_is_regular(self, handle):
        return handle.path.is_file()

    def read_file_handle_dacl_sddl(self, handle):
        return handle.dacl

    def file_handle_identity(self, handle):
        return handle.identity

    def file_handle_open_fd(self, handle, flags):
        return os.open(handle.path, flags)


def make_inputs(tmp_path):
    path = tmp_path / "supervision"
    policy = ProvisioningAclPolicy(
        path, ("SYSTEM", "BUILTIN\\Administrators"), "full-control"
    )
    return path, policy



class FakeDpapi:
    @staticmethod
    def CryptProtectData(data, description, entropy, _reserved, _prompt, _flags):
        return b"protected:" + bytes(entropy) + b":" + bytes(data)

    @staticmethod
    def CryptUnprotectData(data, entropy, _reserved, _prompt, _flags):
        prefix = b"protected:" + bytes(entropy) + b":"
        if not data.startswith(prefix):
            raise ValueError("DPAPI entropy mismatch")
        return "attestation", data[len(prefix):]


def test_attestation_store_roundtrips_under_trusted_parent_and_dpapi(tmp_path):
    adapter = Adapter()
    adapter.parent.path = tmp_path
    root_path = tmp_path / "supervision"
    attestation = WindowsSupervisionRootAttestation(
        path=str(root_path),
        identity=WindowsDirectoryIdentity(7, 42),
        directory_dacl_sddl="D:P(A;;FA;;;S-1-5-18)",
        file_dacl_sddl="D:P(A;;FA;;;S-1-5-18)",
    )
    store = WindowsSupervisionRootAttestationStore(
        adapter, adapter.parent,
        expected_parent_identity=adapter.parent.identity,
        expected_parent_dacl_sddl=adapter.parent_dacl,
        expected_file_dacl_sddl=adapter.dacl,
        win32crypt=FakeDpapi,
    )

    name = store.store(root_path.name, root_path, attestation)
    loaded = store.load(root_path.name, root_path)

    assert name.startswith("supervision-root-")
    assert loaded == attestation


def test_attestation_store_rejects_wrong_path_and_parent_identity(tmp_path):
    adapter = Adapter()
    adapter.parent.path = tmp_path
    root_path = tmp_path / "supervision"
    attestation = WindowsSupervisionRootAttestation(
        path=str(root_path),
        identity=WindowsDirectoryIdentity(7, 42),
        directory_dacl_sddl=adapter.dacl,
        file_dacl_sddl=adapter.dacl,
    )
    store = WindowsSupervisionRootAttestationStore(
        adapter, adapter.parent,
        expected_parent_identity=adapter.parent.identity,
        expected_parent_dacl_sddl=adapter.parent_dacl,
        expected_file_dacl_sddl=adapter.dacl,
        win32crypt=FakeDpapi,
    )
    with pytest.raises(WindowsAclError, match="does not match"):
        store.store(root_path.name, tmp_path / "other", attestation)

    adapter.parent_identity = WindowsDirectoryIdentity(1, 999)
    with pytest.raises(WindowsAclError, match="parent identity changed"):
        store.load(root_path.name, root_path)


def test_attestation_store_rejects_dpapi_entropy_for_another_root(tmp_path):
    adapter = Adapter()
    adapter.parent.path = tmp_path
    root_path = tmp_path / "supervision"
    attestation = WindowsSupervisionRootAttestation(
        path=str(root_path),
        identity=WindowsDirectoryIdentity(7, 42),
        directory_dacl_sddl=adapter.dacl,
        file_dacl_sddl=adapter.dacl,
    )
    store = WindowsSupervisionRootAttestationStore(
        adapter, adapter.parent,
        expected_parent_identity=adapter.parent.identity,
        expected_parent_dacl_sddl=adapter.parent_dacl,
        expected_file_dacl_sddl=adapter.dacl,
        win32crypt=FakeDpapi,
    )
    store.store(root_path.name, root_path, attestation)
    # Keep the basename stable so path/name validation passes and the
    # alternate absolute path reaches DPAPI's path-bound entropy check.
    other_root_path = tmp_path / "different-parent" / root_path.name
    with pytest.raises(WindowsAclError, match="DPAPI"):
        store.load(root_path.name, other_root_path)


def test_provisioner_creates_root_by_parent_handle_and_returns_verified_lease(tmp_path):
    adapter = Adapter()
    path, policy = make_inputs(tmp_path)

    lease = WindowsSupervisionRootProvisioner(adapter).create(
        parent_handle=adapter.parent,
        parent_identity=adapter.parent.identity,
        root_name=path.name,
        root_path=path,
        policy=policy,
    )

    assert adapter.created and adapter.created[0][0] == "supervision"
    assert adapter.created[0][1] > 0
    assert adapter.writes == [lease.attestation.directory_dacl_sddl]
    assert lease.attestation.identity == adapter.child.identity
    assert lease.attestation.file_dacl_sddl == lease.attestation.directory_dacl_sddl.replace(";OICI;", ";;")
    assert lease.directory_handle is adapter.child
    assert not adapter.child.closed
    lease.close()
    assert adapter.child.closed



def test_provisioner_reopens_existing_root_only_when_identity_and_dacl_match(tmp_path):
    adapter = Adapter()
    path, _policy = make_inputs(tmp_path)
    attestation = WindowsSupervisionRootAttestation(
        path=str(path),
        identity=adapter.child.identity,
        directory_dacl_sddl=adapter.dacl,
        file_dacl_sddl=adapter.dacl,
    )

    lease = WindowsSupervisionRootProvisioner(adapter).open_existing(
        parent_handle=adapter.parent,
        parent_identity=adapter.parent.identity,
        root_name=path.name,
        root_path=path,
        attestation=attestation,
    )

    assert lease.directory_handle is adapter.child
    assert lease.attestation is attestation
    assert adapter.writes == []
    assert adapter.created == []
    lease.close()
    assert adapter.child.closed


def test_provisioner_rejects_existing_root_identity_or_dacl_mismatch(tmp_path):
    for mismatch in ("identity", "dacl"):
        adapter = Adapter()
        path, _policy = make_inputs(tmp_path)
        attestation = WindowsSupervisionRootAttestation(
            path=str(path),
            identity=WindowsDirectoryIdentity(1, 999) if mismatch == "identity" else adapter.child.identity,
            directory_dacl_sddl="D:P(A;;FA;;;S-1-5-19)" if mismatch == "dacl" else adapter.dacl,
            file_dacl_sddl=adapter.dacl,
        )
        with pytest.raises(WindowsAclError):
            WindowsSupervisionRootProvisioner(adapter).open_existing(
                parent_handle=adapter.parent,
                parent_identity=adapter.parent.identity,
                root_name=path.name,
                root_path=path,
                attestation=attestation,
            )
        assert adapter.child.closed
        assert adapter.writes == []


def test_provisioner_rejects_changed_parent_identity_before_creation(tmp_path):
    adapter = Adapter()
    path, policy = make_inputs(tmp_path)
    adapter.parent_identity = WindowsDirectoryIdentity(1, 99)

    with pytest.raises(WindowsAclError, match="parent identity changed"):
        WindowsSupervisionRootProvisioner(adapter).create(
            parent_handle=adapter.parent,
            parent_identity=adapter.parent.identity,
            root_name=path.name,
            root_path=path,
            policy=policy,
        )

    assert adapter.created == []
    assert adapter.writes == []


@pytest.mark.parametrize("directory,reparse", [(False, False), (True, True)])
def test_provisioner_rejects_non_directory_or_reparse_child(tmp_path, directory, reparse):
    adapter = Adapter()
    path, policy = make_inputs(tmp_path)
    adapter.child_directory, adapter.child_reparse = directory, reparse

    with pytest.raises(WindowsAclError):
        WindowsSupervisionRootProvisioner(adapter).create(
            parent_handle=adapter.parent,
            parent_identity=adapter.parent.identity,
            root_name=path.name,
            root_path=path,
            policy=policy,
        )

    assert adapter.writes == []
    assert adapter.child.closed


def test_provisioner_rejects_dacl_readback_mismatch_and_closes_untrusted_root(tmp_path):
    adapter = Adapter()
    adapter.dacl_mismatch = True
    path, policy = make_inputs(tmp_path)

    with pytest.raises(WindowsAclError, match="DACL"):
        WindowsSupervisionRootProvisioner(adapter).create(
            parent_handle=adapter.parent,
            parent_identity=adapter.parent.identity,
            root_name=path.name,
            root_path=path,
            policy=policy,
        )

    assert len(adapter.writes) == 1
    assert adapter.child.closed


def test_provisioner_rejects_policy_for_another_path_before_creation(tmp_path):
    adapter = Adapter()
    path, policy = make_inputs(tmp_path)
    wrong = ProvisioningAclPolicy(
        tmp_path / "other", policy.principals, policy.service_rights
    )

    with pytest.raises(WindowsAclError, match="exact requested path"):
        WindowsSupervisionRootProvisioner(adapter).create(
            parent_handle=adapter.parent,
            parent_identity=adapter.parent.identity,
            root_name=path.name,
            root_path=path,
            policy=wrong,
        )

    assert adapter.created == []


@pytest.mark.skipif(
    __import__("os").name != "nt"
    or __import__("os").environ.get("FRANKENSTEIN_RUN_WINDOWS_SUPERVISION_ROOT_TESTS") != "1",
    reason="opt-in native Windows create-and-protect verification",
)
def test_opt_in_native_windows_supervision_root_creation_and_dacl(tmp_path):
    from integrations.windows_acl import protected_dacl_sddl_matches
    from integrations.windows_acl_pywin32_handles import PyWin32WindowsHandleAclAdapter

    adapter = PyWin32WindowsHandleAclAdapter(allow_mutation=True)
    path = tmp_path / "native-supervision-root"
    # Grant the interactive test account full control so pytest can remove
    # the protected directory after verification. Production roots remain
    # restricted to their separately reviewed service principals.
    policy = ProvisioningAclPolicy(
        path,
        ("SYSTEM", "BUILTIN\\Administrators", "NT AUTHORITY\\INTERACTIVE"),
        "full-control",
    )
    parent = adapter.open_directory(tmp_path)
    parent_identity = adapter.handle_identity(parent)
    lease = None
    try:
        lease = WindowsSupervisionRootProvisioner(adapter).create(
            parent_handle=parent,
            parent_identity=parent_identity,
            root_name=path.name,
            root_path=path,
            policy=policy,
        )
        assert adapter.handle_is_directory(lease.directory_handle)
        assert not adapter.handle_is_reparse_point(lease.directory_handle)
        assert adapter.handle_identity(lease.directory_handle) == lease.attestation.identity
        assert protected_dacl_sddl_matches(
            adapter.read_handle_dacl_sddl(lease.directory_handle),
            lease.attestation.directory_dacl_sddl,
        )
        reopened = WindowsSupervisionRootProvisioner(adapter).open_existing(
            parent_handle=parent,
            parent_identity=parent_identity,
            root_name=path.name,
            root_path=path,
            attestation=lease.attestation,
        )
        assert adapter.handle_identity(reopened.directory_handle) == lease.attestation.identity
        reopened.close()
        marker = adapter.create_file_child(
            lease.directory_handle, "enumeration-probe.tmp",
            desired_access=0x00000001 | 0x00000002 | 0x00020000 | 0x00000080 | 0x00100000,
        )
        marker.close()
        assert "enumeration-probe.tmp" in adapter.enumerate_child_names(lease.directory_handle)
        (path / "enumeration-probe.tmp").unlink()
    finally:
        if lease is not None:
            lease.close()
        parent.close()
        marker_path = path / "enumeration-probe.tmp"
        if marker_path.exists():
            marker_path.unlink()
        if path.exists():
            path.rmdir()


@pytest.mark.skipif(
    __import__("os").name != "nt"
    or __import__("os").environ.get("FRANKENSTEIN_RUN_WINDOWS_SUPERVISION_ROOT_TESTS") != "1",
    reason="opt-in native Windows handle-relative enumeration verification",
)
def test_opt_in_native_windows_supervision_root_can_enumerate_children_by_handle(tmp_path):
    from integrations.windows_acl_pywin32_handles import PyWin32WindowsHandleAclAdapter

    adapter = PyWin32WindowsHandleAclAdapter()
    parent = adapter.open_directory(tmp_path)
    directory = None
    marker = None
    path = tmp_path / "enumeration-probe"
    try:
        directory = adapter.create_directory_child(
            parent, path.name,
            desired_access=0x00000001 | 0x00000080 | 0x00000020
            | 0x00100000 | 0x00020000 | 0x00040000,
        )
        marker = adapter.create_file_child(
            directory, "enumeration-probe.tmp",
            desired_access=0x00000001 | 0x00000002 | 0x00020000 | 0x00000080 | 0x00100000,
        )
        marker.close()
        marker = None
        names = adapter.enumerate_child_names(directory)
        assert "enumeration-probe.tmp" in names
    finally:
        if marker is not None:
            marker.close()
        if directory is not None:
            directory.close()
        parent.close()
        probe = path / "enumeration-probe.tmp"
        if probe.exists():
            probe.unlink()
        if path.exists():
            path.rmdir()
