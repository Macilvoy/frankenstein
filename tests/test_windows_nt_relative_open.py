from __future__ import annotations

import ctypes
from types import SimpleNamespace

import pytest

from integrations.windows_nt_relative_open import (
    NativeWindowsRelativeDirectoryOpener,
    _ObjectAttributes,
    _UnicodeString,
)


class NtCreateFileStub:
    def __init__(self, status=0):
        self.status = status
        self.calls = []
        self.restype = None
        self.argtypes = None

    def __call__(self, output, desired, attributes, io_status, allocation,
                 file_attributes, share, disposition, options, ea, ea_length):
        attrs = ctypes.cast(
            attributes, ctypes.POINTER(_ObjectAttributes)
        ).contents
        name = attrs.ObjectName.contents
        self.calls.append({
            "root": attrs.RootDirectory,
            "name": ctypes.wstring_at(name.Buffer, name.Length // 2),
            "attributes": attrs.Attributes,
            "desired": desired,
            "share": share,
            "disposition": disposition,
            "options": options,
            "allocation": allocation,
            "file_attributes": file_attributes,
            "ea": ea,
            "ea_length": ea_length,
        })
        if self.status >= 0:
            ctypes.cast(output, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(0x123456)
        return self.status


class Win32FileStub:
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000
    FILE_FLAG_OPEN_REPARSE_POINT = 0x00200000
    FILE_SHARE_READ = 1
    FILE_SHARE_WRITE = 2
    FILE_SHARE_DELETE = 4
    OPEN_EXISTING = 3

    def __init__(self):
        self.calls = []

    def CreateFile(self, *args):
        self.calls.append(args)
        return "root-handle"


def make_opener(status=0):
    nt = NtCreateFileStub(status)
    file = Win32FileStub()
    con = SimpleNamespace(READ_CONTROL=0x20000, WRITE_DAC=0x40000, FILE_READ_ATTRIBUTES=0x80)
    opener = NativeWindowsRelativeDirectoryOpener(
        win32file=file,
        win32con=con,
        handle_factory=lambda value: ("handle", value),
        ntdll=SimpleNamespace(NtCreateFile=nt),
    )
    return opener, nt, file


def test_open_root_only_accepts_local_drive_volume_roots():
    opener, _nt, file = make_opener()

    assert opener.open_root("C:\\\\") == "root-handle"
    assert len(file.calls) == 1
    assert file.calls[0][0] == "C:\\\\"
    assert file.calls[0][1] & opener.FILE_TRAVERSE

    for unsafe in ("C:", "C:\\\\folder", "\\\\server\\share\\", "\\\\?\\C:\\\\"):
        with pytest.raises(ValueError, match="drive-letter"):
            opener.open_root(unsafe)


def test_open_child_uses_parent_handle_and_no_follow_directory_options():
    opener, nt, _file = make_opener()

    result = opener.open_child(0x9876, "ProgramData")

    assert result == ("handle", 0x123456)
    assert nt.calls == [{
        "root": 0x9876,
        "name": "ProgramData",
        "attributes": opener.OBJ_CASE_INSENSITIVE,
        "desired": 0x20000 | 0x40000 | 0x80 | opener.FILE_TRAVERSE | opener.SYNCHRONIZE,
        "share": opener.FILE_SHARE_ALL,
        "disposition": opener.FILE_OPEN,
        "options": (
            opener.FILE_DIRECTORY_FILE
            | opener.FILE_OPEN_REPARSE_POINT
            | opener.FILE_SYNCHRONOUS_IO_NONALERT
        ),
        "allocation": None,
        "file_attributes": 0,
        "ea": None,
        "ea_length": 0,
    }]


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\\\b", "C:", "bad.", "bad "])
def test_open_child_rejects_non_component_names(name):
    opener, nt, _file = make_opener()

    with pytest.raises(ValueError, match="single safe directory component"):
        opener.open_child(0x9876, name)

    assert nt.calls == []


def test_open_child_fails_closed_on_ntcreatefile_error():
    opener, nt, _file = make_opener(status=-0x3FFFFFFF)

    with pytest.raises(OSError, match="relative to its parent"):
        opener.open_child(0x9876, "child")

    assert len(nt.calls) == 1


def test_native_structures_use_pointer_sized_handle_fields():
    assert _ObjectAttributes.RootDirectory.offset > _ObjectAttributes.Length.offset
    assert _UnicodeString.Buffer.offset > _UnicodeString.Length.offset



def test_open_child_rejects_embedded_null():
    opener, nt, _file = make_opener()

    with pytest.raises(ValueError, match="single safe directory component"):
        opener.open_child(0x9876, "bad\\x00name")

    assert nt.calls == []
