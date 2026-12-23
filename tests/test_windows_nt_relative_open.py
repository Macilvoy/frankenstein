from __future__ import annotations

import ctypes
from types import SimpleNamespace

import pytest

from integrations.windows_nt_relative_open import (
    NativeWindowsRelativeDirectoryOpener,
    _ObjectAttributes,
    _UnicodeString,
    _IoStatusBlock,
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


def make_opener(status=0):
    nt = NtCreateFileStub(status)
    con = SimpleNamespace(READ_CONTROL=0x20000, WRITE_DAC=0x40000)
    opener = NativeWindowsRelativeDirectoryOpener(
        win32con=con,
        handle_factory=lambda value: ("handle", value),
        ntdll=SimpleNamespace(NtCreateFile=nt),
    )
    return opener, nt


def test_open_root_uses_fully_qualified_native_name_and_accepts_local_drive_only():
    opener, nt = make_opener()
    root = "C:" + chr(92)

    assert opener.open_root(root) == ("handle", 0x123456)
    assert nt.calls[0]["root"] is None
    assert nt.calls[0]["name"] == chr(92) + "??" + chr(92) + "C:" + chr(92)
    assert nt.calls[0]["desired"] & opener.FILE_TRAVERSE
    assert nt.calls[0]["options"] & opener.FILE_OPEN_REPARSE_POINT

    unsafe_roots = (
        "C:",
        "C:" + chr(92) + "folder",
        chr(92) * 2 + "server" + chr(92) + "share" + chr(92),
        chr(92) * 2 + "?" + chr(92) + "C:" + chr(92),
    )
    for unsafe in unsafe_roots:
        with pytest.raises(ValueError, match="drive-letter"):
            opener.open_root(unsafe)


def test_open_child_uses_parent_handle_and_no_follow_directory_options():
    opener, nt = make_opener()

    result = opener.open_child(0x9876, "ProgramData")

    assert result == ("handle", 0x123456)
    assert nt.calls == [{
        "root": 0x9876,
        "name": "ProgramData",
        "attributes": opener.OBJ_CASE_INSENSITIVE,
        "desired": 0x20000 | 0x40000 | opener.FILE_READ_ATTRIBUTES | opener.FILE_LIST_DIRECTORY | opener.FILE_TRAVERSE | opener.SYNCHRONIZE,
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


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b", "a\\\\b", "C:", "bad.", "bad "])
def test_open_child_rejects_non_component_names(name):
    opener, nt = make_opener()

    with pytest.raises(ValueError, match="single safe directory component"):
        opener.open_child(0x9876, name)

    assert nt.calls == []


def test_open_child_fails_closed_on_ntcreatefile_error():
    opener, nt = make_opener(status=-0x3FFFFFFF)

    with pytest.raises(OSError, match="NtCreateFile could not open"):
        opener.open_child(0x9876, "child")

    assert len(nt.calls) == 1


def test_open_child_accepts_explicit_traversal_only_access_mask():
    opener, nt = make_opener()
    opener.open_child(0x9876, "Users", desired_access=0x80 | 0x20 | 0x00100000)
    assert nt.calls[0]["desired"] == 0x80 | 0x20 | 0x00100000


def test_native_structures_use_pointer_sized_handle_fields():
    assert _ObjectAttributes.RootDirectory.offset > _ObjectAttributes.Length.offset
    assert _UnicodeString.Buffer.offset > _UnicodeString.Length.offset



def test_open_child_rejects_embedded_null():
    opener, nt = make_opener()

    with pytest.raises(ValueError, match="single safe directory component"):
        opener.open_child(0x9876, "bad\x00name")

    assert nt.calls == []



def test_open_file_child_uses_parent_handle_and_non_directory_no_follow_options():
    opener, nt = make_opener()
    access = 0x00000001 | 0x00000002 | opener.FILE_READ_ATTRIBUTES | opener.SYNCHRONIZE

    result = opener.open_file_child(0x9876, "provisioning.lock", desired_access=access)

    assert result == ("handle", 0x123456)
    call = nt.calls[0]
    assert call["root"] == 0x9876
    assert call["name"] == "provisioning.lock"
    assert call["desired"] == access
    assert call["disposition"] == opener.FILE_OPEN
    assert call["options"] == (
        opener.FILE_NON_DIRECTORY_FILE
        | opener.FILE_OPEN_REPARSE_POINT
        | opener.FILE_SYNCHRONOUS_IO_NONALERT
    )


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\b", "C:", "bad.", "bad "])
def test_open_file_child_rejects_unsafe_components(name):
    opener, nt = make_opener()
    with pytest.raises(ValueError, match="single safe file component"):
        opener.open_file_child(0x9876, name, desired_access=1)
    assert nt.calls == []


def test_open_file_child_requires_explicit_positive_access_mask():
    opener, nt = make_opener()
    for access in (0, -1, True, None):
        with pytest.raises(ValueError, match="explicit positive"):
            opener.open_file_child(0x9876, "journal", desired_access=access)
    assert nt.calls == []



def test_create_file_child_uses_create_new_and_exclusive_parent_relative_open():
    opener, nt = make_opener()
    access = 0x00000001 | 0x00000002 | 0x00020000 | opener.FILE_READ_ATTRIBUTES | opener.SYNCHRONIZE

    result = opener.create_file_child(0x9876, "reconnect-abc.dpapi", desired_access=access)

    assert result == ("handle", 0x123456)
    call = nt.calls[0]
    assert call["root"] == 0x9876
    assert call["name"] == "reconnect-abc.dpapi"
    assert call["desired"] == access
    assert call["disposition"] == opener.FILE_CREATE
    assert call["share"] == 0
    assert call["options"] == (
        opener.FILE_NON_DIRECTORY_FILE
        | opener.FILE_OPEN_REPARSE_POINT
        | opener.FILE_SYNCHRONOUS_IO_NONALERT
    )


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\\\b", "C:", "bad.", "bad "])
def test_create_file_child_rejects_unsafe_components(name):
    opener, nt = make_opener()
    with pytest.raises(ValueError, match="single safe file component"):
        opener.create_file_child(0x9876, name, desired_access=1)
    assert nt.calls == []


def test_create_file_child_requires_explicit_positive_access_mask():
    opener, nt = make_opener()
    for access in (0, -1, True, None):
        with pytest.raises(ValueError, match="explicit positive"):
            opener.create_file_child(0x9876, "cap.dpapi", desired_access=access)
    assert nt.calls == []


def test_create_directory_child_uses_parent_relative_create_new_directory_open():
    opener, nt = make_opener()
    access = 0x00020000 | 0x00040000 | opener.FILE_READ_ATTRIBUTES | opener.FILE_TRAVERSE | opener.SYNCHRONIZE

    result = opener.create_directory_child(0x9876, "supervision", desired_access=access)

    assert result == ("handle", 0x123456)
    call = nt.calls[0]
    assert call["root"] == 0x9876
    assert call["name"] == "supervision"
    assert call["desired"] == access
    assert call["disposition"] == opener.FILE_CREATE
    assert call["share"] == opener.FILE_SHARE_ALL
    assert call["file_attributes"] == 0x00000010
    assert call["options"] == (
        opener.FILE_DIRECTORY_FILE
        | opener.FILE_OPEN_REPARSE_POINT
        | opener.FILE_SYNCHRONOUS_IO_NONALERT
    )


@pytest.mark.parametrize("name", ["", ".", "..", "a/b", "a\\\\b", "C:", "bad.", "bad "])
def test_create_directory_child_rejects_unsafe_components(name):
    opener, nt = make_opener()
    with pytest.raises(ValueError, match="single safe directory component"):
        opener.create_directory_child(0x9876, name, desired_access=1)
    assert nt.calls == []


def test_create_directory_child_requires_explicit_positive_access_mask():
    opener, nt = make_opener()
    for access in (0, -1, True, None):
        with pytest.raises(ValueError, match="explicit positive"):
            opener.create_directory_child(0x9876, "supervision", desired_access=access)
    assert nt.calls == []


def test_enumerate_child_names_uses_existing_directory_handle_and_parses_entries():
    import struct
    opener, nt = make_opener()
    first = "alpha.json".encode("utf-16-le")
    second = "beta.json".encode("utf-16-le")
    entry1_size = 12 + len(first)
    entry1 = struct.pack("<III", entry1_size, 1, len(first)) + first
    entry2 = struct.pack("<III", 0, 2, len(second)) + second
    payload = entry1 + entry2

    class Query:
        def __init__(self):
            self.restype = None
            self.argtypes = None
            self.calls = 0
        def __call__(self, handle, event, apc, context, iosb, buffer, length,
                     info_class, single, filename, restart):
            assert handle.value == 0x9876
            assert info_class == 12 and single == 0
            self.calls += 1
            if self.calls == 1:
                assert restart == 1
                ctypes.memmove(buffer, payload, len(payload))
                # _IoStatusBlock.Information is pointer-sized at offset sizeof(void*).
                ctypes.c_size_t.from_address(
                    ctypes.addressof(ctypes.cast(iosb, ctypes.POINTER(_IoStatusBlock)).contents)
                    + ctypes.sizeof(ctypes.c_void_p)
                ).value = len(payload)
                return 0
            assert restart == 0
            return -2147483642  # STATUS_NO_MORE_FILES

    opener._ntdll.NtQueryDirectoryFile = Query()
    assert opener.enumerate_child_names(0x9876) == ("alpha.json", "beta.json")


def test_enumerate_child_names_rejects_native_query_failure():
    opener, _nt = make_opener()
    class Query:
        def __call__(self, *args):
            return -1
    opener._ntdll.NtQueryDirectoryFile = Query()
    with pytest.raises(OSError, match="enumerate"):
        opener.enumerate_child_names(0x9876)
