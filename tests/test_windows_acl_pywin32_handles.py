from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_HAS_PYWIN32 = (
    importlib.util.find_spec("win32file") is not None
    and importlib.util.find_spec("win32security") is not None
)

from integrations.windows_acl import WindowsAclError
from integrations.windows_acl_pywin32_handles import PyWin32WindowsHandleAclAdapter


class RawHandle:
    def __init__(self):
        self.close_calls = 0

    def Close(self):
        self.close_calls += 1


class FakeWin32:
    def __init__(self):
        self.handle = RawHandle()
        self.open_calls = []
        self.info = (0x10, None, None, None, 0x1234, 0, 0, 1, 0x2, 0x3)
        self.security_reads = []
        self.security_writes = []
        self.descriptor = SimpleNamespace(
            GetSecurityDescriptorDacl=lambda: "DACL",
            GetSecurityDescriptorControl=lambda: (self.descriptor_control, 1),
        )
        self.descriptor_control = 0x1000
        self.security = SimpleNamespace(
            SE_FILE_OBJECT=1,
            DACL_SECURITY_INFORMATION=0x4,
            PROTECTED_DACL_SECURITY_INFORMATION=0x80000000,
            SDDL_REVISION_1=1,
            GetSecurityInfo=self.get_security_info,
            GetSecurityDescriptorControl=lambda descriptor: (self.descriptor_control, 1),
            ConvertSecurityDescriptorToStringSecurityDescriptor=self.to_sddl,
            ConvertStringSecurityDescriptorToSecurityDescriptor=self.from_sddl,
            SetSecurityInfo=self.set_security_info,
        )
        self.file = SimpleNamespace(
            FILE_SHARE_READ=1,
            FILE_SHARE_WRITE=2,
            FILE_SHARE_DELETE=4,
            FILE_FLAG_BACKUP_SEMANTICS=0x02000000,
            FILE_FLAG_OPEN_REPARSE_POINT=0x00200000,
            OPEN_EXISTING=3,
            FILE_ATTRIBUTE_DIRECTORY=0x10,
            CreateFile=self.create_file,
            GetFileInformationByHandle=self.get_info,
        )
        self.con = SimpleNamespace(
            READ_CONTROL=0x00020000,
            WRITE_DAC=0x00040000,
        )

    def create_file(self, *args):
        self.open_calls.append(args)
        return self.handle

    def get_info(self, handle):
        assert handle is self.handle or isinstance(handle, RawHandle)
        return self.info

    def get_security_info(self, handle, object_type, information):
        self.security_reads.append((handle, object_type, information))
        return self.descriptor

    def to_sddl(self, descriptor, revision, information):
        assert descriptor is self.descriptor
        assert revision == 1
        assert information == 0x4
        return "D:(A;OICI;FA;;;S-1-5-18)"

    def from_sddl(self, sddl, revision):
        assert revision == 1
        return self.descriptor

    def set_security_info(self, *args):
        self.security_writes.append(args)


class FakeRelativeOpener:
    def __init__(self, fake):
        self.fake = fake
        self.root_calls = []
        self.child_calls = []
        self.file_calls = []
        self.create_calls = []

    def create_file_child(self, parent, name, desired_access):
        self.create_calls.append((parent, name, desired_access))
        return RawHandle()

    def open_file_child(self, parent, name, desired_access):
        self.file_calls.append((parent, name, desired_access))
        return RawHandle()

    def open_root(self, root):
        self.root_calls.append(root)
        return self.fake.handle

    def open_child(self, parent, name, desired_access=None):
        self.child_calls.append((parent, name, desired_access))
        return RawHandle()


def make_adapter(*, allow_mutation=False):
    fake = FakeWin32()
    relative_opener = FakeRelativeOpener(fake)
    adapter = PyWin32WindowsHandleAclAdapter(
        allow_mutation=allow_mutation,
        win32security=fake.security,
        win32file=fake.file,
        win32con=fake.con,
        relative_opener=relative_opener,
    )
    adapter._test_relative_opener = relative_opener
    return adapter, fake


def test_open_directory_requests_handle_security_access_and_no_reparse_follow(tmp_path):
    adapter, fake = make_adapter()
    path = tmp_path / "private"
    handle = adapter.open_directory(path)

    assert fake.open_calls == [(
        str(path),
        fake.con.READ_CONTROL | fake.con.WRITE_DAC | 0x80 | 0x1,
        fake.file.FILE_SHARE_READ | fake.file.FILE_SHARE_WRITE | fake.file.FILE_SHARE_DELETE,
        None,
        fake.file.OPEN_EXISTING,
        fake.file.FILE_FLAG_BACKUP_SEMANTICS | fake.file.FILE_FLAG_OPEN_REPARSE_POINT,
        None,
    )]
    handle.close()
    assert fake.handle.close_calls == 1


def test_handle_identity_and_type_are_read_from_open_handle():
    adapter, fake = make_adapter()
    handle = adapter.open_directory(Path("C:/private"))

    assert adapter.handle_identity(handle).volume_serial == 0x1234
    assert adapter.handle_identity(handle).file_index == (0x2 << 32) | 0x3
    assert adapter.handle_is_directory(handle)
    assert not adapter.handle_is_reparse_point(handle)

    fake.info = (0x10 | 0x400, None, None, None, 0x1234, 0, 0, 1, 0x2, 0x3)
    assert adapter.handle_is_reparse_point(handle)
    handle.close()


def test_dacl_read_uses_get_security_info_on_same_handle():
    adapter, fake = make_adapter()
    handle = adapter.open_directory(Path("C:/private"))

    assert adapter.read_handle_dacl_sddl(handle) == "D:P(A;OICI;FA;;;S-1-5-18)"
    assert fake.security_reads == [(fake.handle, 1, 0x4)]
    handle.close()


def test_dacl_read_omits_protected_marker_when_control_bit_is_not_set():
    adapter, fake = make_adapter()
    fake.descriptor_control = 0
    handle = adapter.open_directory(Path("C:/private"))

    assert adapter.read_handle_dacl_sddl(handle) == "D:(A;OICI;FA;;;S-1-5-18)"
    handle.close()


def test_handle_dacl_mutation_is_disabled_by_default():
    adapter, fake = make_adapter()
    handle = adapter.open_directory(Path("C:/private"))

    with pytest.raises(WindowsAclError, match="disabled"):
        adapter.write_handle_dacl_sddl(handle, "D:P(A;;FA;;;S-1-5-18)")
    assert fake.security_writes == []
    handle.close()


def test_enabled_handle_dacl_mutation_uses_set_security_info_on_same_handle():
    adapter, fake = make_adapter(allow_mutation=True)
    handle = adapter.open_directory(Path("C:/private"))

    adapter.write_handle_dacl_sddl(handle, "D:P(A;;FA;;;S-1-5-18)")

    assert fake.security_writes == [(
        fake.handle, 1, 0x80000004, None, None, "DACL", None
    )]
    handle.close()


def test_null_dacl_is_rejected_before_security_write():
    adapter, fake = make_adapter(allow_mutation=True)
    fake.descriptor.GetSecurityDescriptorDacl = lambda: None
    handle = adapter.open_directory(Path("C:/private"))

    with pytest.raises(WindowsAclError, match="NULL DACL"):
        adapter.write_handle_dacl_sddl(handle, "D:P")
    assert fake.security_writes == []
    handle.close()


def test_closed_handle_cannot_be_reused():
    adapter, _fake = make_adapter()
    handle = adapter.open_directory(Path("C:/private"))
    handle.close()

    with pytest.raises(WindowsAclError, match="closed"):
        adapter.handle_identity(handle)


@pytest.mark.skipif(
    os.name != "nt"
    or os.environ.get("FRANKENSTEIN_RUN_WINDOWS_ACL_READ_TESTS") != "1"
    or not _HAS_PYWIN32,
    reason="opt-in, read-only Windows handle API verification",
)
def test_opt_in_windows_handle_open_identity_and_dacl_read(tmp_path):
    directory = tmp_path / "handle-acl-read-only"
    directory.mkdir()
    adapter = PyWin32WindowsHandleAclAdapter()
    handle = adapter.open_directory(directory)
    try:
        assert adapter.handle_is_directory(handle)
        assert not adapter.handle_is_reparse_point(handle)
        identity = adapter.handle_identity(handle)
        assert identity.volume_serial > 0
        assert identity.file_index > 0
        assert adapter.read_handle_dacl_sddl(handle).startswith("D:")
    finally:
        handle.close()


def test_relative_root_and_child_opens_use_injected_native_opener():
    adapter, fake = make_adapter()
    opener = adapter._test_relative_opener

    root = adapter.open_directory_root("C:\\")
    child = adapter.open_directory_child(root, "ProgramData")

    assert opener.root_calls == []
    assert opener.child_calls == [(
        fake.handle,
        "ProgramData",
        adapter._constants.READ_CONTROL | adapter._constants.WRITE_DAC
        | 0x80 | 0x1 | 0x20 | 0x00100000,
    )]
    assert len(fake.open_calls) == 1
    root_open = fake.open_calls[0]
    assert root_open[0] == "C:\\"
    # Root is only a traversal anchor; do not request WRITE_DAC on C:\.
    assert root_open[1] == 0x80 | 0x20 | 0x00100000 | 0x1
    assert root_open[4] == fake.file.OPEN_EXISTING
    assert root_open[5] == (
        fake.file.FILE_FLAG_BACKUP_SEMANTICS
        | fake.file.FILE_FLAG_OPEN_REPARSE_POINT
    )
    child.close()
    root.close()



def test_native_relative_child_open_rejects_invalid_parent_handle():
    adapter, _fake = make_adapter()
    with pytest.raises(WindowsAclError, match="invalid or closed"):
        adapter.open_directory_child(object(), "child")


def test_direct_child_open_defaults_to_final_target_access():
    adapter, fake = make_adapter()
    root = adapter.open_directory_root("C:\\")
    child = adapter.open_directory_child(root, "child")

    assert adapter._test_relative_opener.child_calls[-1][2] == (
        adapter._constants.READ_CONTROL
        | adapter._constants.WRITE_DAC
        | 0x80
        | 0x1
        | 0x20
        | 0x00100000
    )
    child.close()
    root.close()


def test_native_relative_child_open_wraps_and_owns_returned_handle():
    adapter, _fake = make_adapter()
    root = adapter.open_directory_root("C:\\")
    child = adapter.open_directory_child(root, "child")
    raw = child.raw_handle

    child.close()
    child.close()

    assert raw.close_calls == 1
    root.close()


@pytest.mark.skipif(
    os.name != "nt"
    or os.environ.get("FRANKENSTEIN_RUN_WINDOWS_ACL_READ_TESTS") != "1"
    or not _HAS_PYWIN32,
    reason="opt-in, read-only Windows parent-relative traversal verification",
)
def test_opt_in_windows_trusted_parent_walk_reads_final_directory_dacl(tmp_path):
    from integrations.windows_acl_handles import open_directory_anchored

    directory = tmp_path / "trusted-parent" / "nested"
    directory.mkdir(parents=True)
    adapter = PyWin32WindowsHandleAclAdapter()
    (directory / "enumeration-probe.json").write_text("probe", encoding="utf-8")
    handle = open_directory_anchored(directory, adapter)
    try:
        assert adapter.handle_is_directory(handle)
        assert not adapter.handle_is_reparse_point(handle)
        assert adapter.handle_identity(handle).file_index > 0
        assert adapter.read_handle_dacl_sddl(handle).startswith("D:")
        assert "enumeration-probe.json" in adapter.enumerate_child_names(handle)
    finally:
        handle.close()


def test_win32con_does_not_need_file_read_attributes_constant():
    adapter, fake = make_adapter()
    assert not hasattr(fake.con, "FILE_READ_ATTRIBUTES")
    handle = adapter.open_directory(Path("C:/private"))
    assert fake.open_calls[0][1] == 0x00020000 | 0x00040000 | 0x80 | 0x1
    handle.close()



def test_relative_file_open_and_file_metadata_stay_on_open_handle():
    adapter, fake = make_adapter()
    opener = adapter._test_relative_opener
    root = adapter.open_directory_root("C:\\")
    file_handle = adapter.open_file_child(
        root, "provisioning.jsonl", desired_access=0x1 | 0x80 | 0x00100000
    )

    assert opener.child_calls == []
    assert opener.file_calls == [(fake.handle, "provisioning.jsonl", 0x1 | 0x80 | 0x00100000)]
    assert fake.open_calls  # only the trusted volume root used Win32 CreateFile
    assert adapter.file_handle_identity(file_handle).volume_serial == 0x1234
    fake.info = (0, None, None, None, 0x1234, 0, 0, 1, 0x2, 0x3)
    assert adapter.file_handle_is_regular(file_handle)
    assert not adapter.file_handle_is_reparse_point(file_handle)
    assert adapter.read_file_handle_dacl_sddl(file_handle).startswith("D:")

    file_handle.close()
    root.close()


def test_relative_file_open_rejects_directory_and_reparse_metadata():
    adapter, fake = make_adapter()
    root = adapter.open_directory_root("C:\\")
    file_handle = adapter.open_file_child(root, "journal", desired_access=1)
    fake.info = (0x10, None, None, None, 0x1234, 0, 0, 1, 0x2, 0x3)
    assert not adapter.file_handle_is_regular(file_handle)
    fake.info = (0x400, None, None, None, 0x1234, 0, 0, 1, 0x2, 0x3)
    assert adapter.file_handle_is_reparse_point(file_handle)
    file_handle.close()
    root.close()


def test_verified_file_handle_can_be_duplicated_into_short_lived_descriptor(monkeypatch):
    adapter, fake = make_adapter()
    root = adapter.open_directory_root("C:\\")
    handle = adapter.open_file_child(
        root,
        "provisioning.jsonl",
        desired_access=0x00020000 | 0x80 | 0x00100000 | 0x1 | 0x4,
    )
    calls = []
    class Duplicate:
        def Detach(self):
            return 9876

    duplicate = Duplicate()
    api = SimpleNamespace(
        GetCurrentProcess=lambda: "process",
        DuplicateHandle=lambda *args: calls.append(args) or duplicate,
    )
    crt = SimpleNamespace(open_osfhandle=lambda raw, flags: (raw, flags))
    monkeypatch.setitem(sys.modules, "win32api", api)
    monkeypatch.setitem(sys.modules, "msvcrt", crt)

    descriptor = adapter.file_handle_open_fd(handle, os.O_RDONLY)

    assert descriptor[0] == 9876
    assert calls[0][0:3] == ("process", adapter._raw(handle), "process")
    assert calls[0][3:] == (0, False, 0x2)
    handle.close()
    root.close()


@pytest.mark.skipif(
    os.name != "nt"
    or os.environ.get("FRANKENSTEIN_RUN_WINDOWS_ACL_READ_TESTS") != "1"
    or not _HAS_PYWIN32,
    reason="opt-in, read-only Windows duplicated-handle descriptor verification",
)
def test_opt_in_windows_duplicate_handle_descriptor_reads_existing_file(tmp_path):
    from integrations.windows_acl_handles import open_directory_anchored

    directory = tmp_path / "verified-store"
    directory.mkdir()
    expected = b"handle-bound-journal-read"
    (directory / "provisioning.lock").write_bytes(b"")
    (directory / "provisioning.jsonl").write_bytes(expected)
    adapter = PyWin32WindowsHandleAclAdapter()
    parent = open_directory_anchored(directory, adapter)
    lock_handle = adapter.open_file_child(
        parent, "provisioning.lock",
        desired_access=0x00020000 | 0x80 | 0x00100000 | 0x1 | 0x2,
    )
    journal_handle = adapter.open_file_child(
        parent, "provisioning.jsonl",
        desired_access=0x00020000 | 0x80 | 0x00100000 | 0x1 | 0x4,
    )
    lock_fd = read_fd = append_fd = None
    try:
        assert adapter.file_handle_is_regular(journal_handle)
        assert not adapter.file_handle_is_reparse_point(journal_handle)
        identity_before = adapter.file_handle_identity(journal_handle)
        assert identity_before.file_index > 0
        assert adapter.read_file_handle_dacl_sddl(journal_handle).startswith("D:")
        assert adapter.file_handle_identity(journal_handle) == identity_before

        import msvcrt

        lock_fd = adapter.file_handle_open_fd(lock_handle, os.O_RDWR)
        if os.fstat(lock_fd).st_size == 0:
            os.write(lock_fd, b"\0")
            os.fsync(lock_fd)
        os.lseek(lock_fd, 0, os.SEEK_SET)
        msvcrt.locking(lock_fd, msvcrt.LK_LOCK, 1)
        os.lseek(lock_fd, 0, os.SEEK_SET)
        msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)

        read_fd = adapter.file_handle_open_fd(journal_handle, os.O_RDONLY)
        assert os.read(read_fd, len(expected)) == expected
        append_fd = adapter.file_handle_open_fd(
            journal_handle, os.O_WRONLY | os.O_APPEND
        )
        assert os.write(append_fd, b"\nnext-event") == len(b"\nnext-event")
        os.fsync(append_fd)
        os.lseek(read_fd, 0, os.SEEK_SET)
        actual = b""
        while chunk := os.read(read_fd, 4096):
            actual += chunk
        assert actual == expected + b"\nnext-event"
    finally:
        for descriptor in (append_fd, read_fd, lock_fd):
            if descriptor is not None:
                os.close(descriptor)
        journal_handle.close()
        lock_handle.close()
        parent.close()


def test_descriptor_creation_closes_detached_handle_if_crt_adoption_fails(monkeypatch):
    adapter, _fake = make_adapter()
    root = adapter.open_directory_root("C:\\")
    handle = adapter.open_file_child(
        root,
        "provisioning.jsonl",
        desired_access=0x00020000 | 0x80 | 0x00100000 | 0x1 | 0x4,
    )
    closed = []
    class Duplicate:
        def Detach(self):
            return 9876

    api = SimpleNamespace(
        GetCurrentProcess=lambda: "process",
        DuplicateHandle=lambda *args: Duplicate(),
        CloseHandle=lambda raw: closed.append(raw),
    )
    crt = SimpleNamespace(open_osfhandle=lambda raw, flags: (_ for _ in ()).throw(OSError("CRT failure")))
    monkeypatch.setitem(sys.modules, "win32api", api)
    monkeypatch.setitem(sys.modules, "msvcrt", crt)

    with pytest.raises(WindowsAclError, match="descriptor"):
        adapter.file_handle_open_fd(handle, os.O_RDONLY)

    assert closed == [9876]
    handle.close()
    root.close()


def test_readonly_directory_child_open_does_not_request_write_dac():
    adapter, fake = make_adapter()
    root = adapter.open_directory_root("C:\\")
    child = adapter.open_directory_child_readonly(root, "ProgramData")
    desired = adapter._test_relative_opener.child_calls[-1][2]
    assert desired & adapter._constants.READ_CONTROL
    assert not desired & adapter._constants.WRITE_DAC
    assert desired & 0x00000080
    child.close()
    root.close()


@pytest.mark.skipif(
    os.name != "nt"
    or os.environ.get("FRANKENSTEIN_RUN_WINDOWS_ACL_READ_TESTS") != "1"
    or not _HAS_PYWIN32,
    reason="opt-in, read-only native directory observation verification",
)
def test_opt_in_windows_directory_acl_observation_uses_readonly_handle(tmp_path):
    from integrations.windows_provisioning_recovery import WindowsDirectoryAclObservationSource

    directory = tmp_path / "native-observation"
    directory.mkdir()
    adapter = PyWin32WindowsHandleAclAdapter()
    observation = WindowsDirectoryAclObservationSource(adapter).observe(
        "test-directory", directory
    )
    assert observation.resource_identity.startswith("windows:")
    assert observation.value.startswith("D:")
    assert observation.evidence_source == "windows_directory_handle:dacl"



def test_relative_create_file_child_uses_injected_parent_relative_opener():
    adapter, fake = make_adapter()
    root = adapter.open_directory_root("C:\\")
    opener = adapter._test_relative_opener

    handle = adapter.create_file_child(root, "reconnect.dpapi", desired_access=0x123)

    assert opener.create_calls == [(fake.handle, "reconnect.dpapi", 0x123)]
    assert isinstance(handle.raw_handle, RawHandle)
    handle.close()
    root.close()
