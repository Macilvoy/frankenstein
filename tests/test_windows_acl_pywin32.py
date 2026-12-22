from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from integrations.windows_acl import WindowsAclError
from integrations.windows_acl_pywin32 import PyWin32WindowsAclAdapter


class FakePyWin32:
    def __init__(self):
        self.security_descriptor = object()
        self.parsed_descriptor = object()
        self.attributes = 0x10
        self.lookup_calls = []
        self.read_calls = []
        self.write_calls = []
        self.fail_read = False
        self.fail_write = False
        self.security = SimpleNamespace(
            DACL_SECURITY_INFORMATION=0x00000004,
            PROTECTED_DACL_SECURITY_INFORMATION=0x80000000,
            SDDL_REVISION_1=1,
            LookupAccountName=self.lookup_account_name,
            ConvertSidToStringSid=lambda sid: "S-1-5-80-12345",
            GetFileSecurity=self.get_file_security,
            ConvertSecurityDescriptorToStringSecurityDescriptor=self.to_sddl,
            ConvertStringSecurityDescriptorToSecurityDescriptor=self.from_sddl,
            SetFileSecurity=self.set_file_security,
        )
        self.file = SimpleNamespace(
            FILE_ATTRIBUTE_DIRECTORY=0x10,
            FILE_ATTRIBUTE_REPARSE_POINT=0x400,
            GetFileAttributes=self.get_file_attributes,
        )

    def lookup_account_name(self, system, principal):
        self.lookup_calls.append((system, principal))
        return object(), "NT SERVICE", 1

    def get_file_attributes(self, path):
        return self.attributes

    def get_file_security(self, path, information):
        self.read_calls.append((path, information))
        if self.fail_read:
            raise OSError("read failed")
        return self.security_descriptor

    def to_sddl(self, descriptor, revision, information):
        assert descriptor is self.security_descriptor
        assert revision == 1
        assert information == 0x4
        return "D:P(A;OICI;FA;;;S-1-5-80-12345)"

    def from_sddl(self, sddl, revision):
        assert revision == 1
        assert sddl.startswith("D:P")
        return self.parsed_descriptor

    def set_file_security(self, path, information, descriptor):
        self.write_calls.append((path, information, descriptor))
        if self.fail_write:
            raise OSError("write failed")


def make_adapter(*, allow_mutation=False):
    fake = FakePyWin32()
    adapter = PyWin32WindowsAclAdapter(
        allow_mutation=allow_mutation,
        win32security=fake.security,
        win32file=fake.file,
    )
    return adapter, fake


def test_resolve_sid_uses_windows_account_lookup():
    adapter, fake = make_adapter()
    assert adapter.resolve_sid(r"NT SERVICE\FrankensteinWorker") == "S-1-5-80-12345"
    assert fake.lookup_calls == [(None, r"NT SERVICE\FrankensteinWorker")]


def test_inspects_directory_and_reparse_attributes():
    adapter, fake = make_adapter()
    path = Path("C:/ProgramData/Frankenstein")
    assert adapter.is_directory(path)
    assert not adapter.is_reparse_point(path)
    fake.attributes |= fake.file.FILE_ATTRIBUTE_REPARSE_POINT
    assert adapter.is_reparse_point(path)


def test_reads_dacl_and_converts_it_to_sddl():
    adapter, fake = make_adapter()
    assert adapter.read_dacl_sddl(Path("C:/private")) == (
        "D:P(A;OICI;FA;;;S-1-5-80-12345)"
    )
    assert fake.read_calls == [("C:\\private", 0x4)] or len(fake.read_calls) == 1


def test_mutation_is_disabled_by_default():
    adapter, fake = make_adapter()
    with pytest.raises(WindowsAclError, match="disabled"):
        adapter.write_dacl_sddl(Path("C:/private"), "D:P(A;;FA;;;S-1-5-18)")
    assert fake.write_calls == []


def test_enabled_mutation_uses_protected_dacl_information():
    adapter, fake = make_adapter(allow_mutation=True)
    path = Path("C:/private")
    adapter.write_dacl_sddl(path, "D:P(A;;FA;;;S-1-5-18)")
    assert len(fake.write_calls) == 1
    written_path, information, descriptor = fake.write_calls[0]
    assert written_path == str(path)
    assert information == 0x80000004
    assert descriptor is fake.parsed_descriptor


def test_windows_read_and_write_failures_are_sanitized():
    adapter, fake = make_adapter(allow_mutation=True)
    fake.fail_read = True
    with pytest.raises(WindowsAclError, match="could not read"):
        adapter.read_dacl_sddl(Path("C:/private"))
    fake.fail_write = True
    with pytest.raises(WindowsAclError, match="could not apply"):
        adapter.write_dacl_sddl(Path("C:/private"), "D:P(A;;FA;;;S-1-5-18)")
