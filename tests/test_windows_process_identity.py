import os

import pytest

from integrations.windows_process_identity import (
    WindowsProcessIdentity,
    WindowsProcessIdentityError,
    WindowsProcessIdentityInspector,
)


class FakeProcessBackend:
    def __init__(self):
        self.creation = 123456
        self.path = r"C:\Program Files\Hermes\hermes.exe"
        self.volume = 7
        self.file_index = 99
        self.reparse = False
        self.closed = []

    def open_process(self, pid):
        return {"pid": pid}

    def process_creation_time_100ns(self, handle):
        return self.creation

    def process_image_path(self, handle):
        return self.path

    def image_file_identity(self, path):
        assert path == self.path
        return self.volume, self.file_index, self.reparse

    def close_handle(self, handle):
        self.closed.append(handle)


def test_process_identity_inspection_uses_and_closes_one_process_handle():
    backend = FakeProcessBackend()
    inspector = WindowsProcessIdentityInspector(backend)
    identity = inspector.inspect(321)
    assert identity == WindowsProcessIdentity(
        pid=321,
        creation_time_100ns=123456,
        image_path=backend.path,
        image_volume_serial=7,
        image_file_index=99,
    )
    assert backend.closed == [{"pid": 321}]


def test_process_identity_verification_accepts_exact_identity():
    backend = FakeProcessBackend()
    inspector = WindowsProcessIdentityInspector(backend)
    expected = inspector.inspect(321)
    assert inspector.verify(321, expected) == expected
    assert len(backend.closed) == 2


@pytest.mark.parametrize("change", ["creation", "path", "volume", "file_index"])
def test_process_identity_verification_rejects_pid_reuse_or_image_change(change):
    backend = FakeProcessBackend()
    inspector = WindowsProcessIdentityInspector(backend)
    expected = inspector.inspect(321)
    if change == "creation":
        backend.creation += 1
    elif change == "path":
        backend.path = r"C:\Program Files\Other\other.exe"
    elif change == "volume":
        backend.volume += 1
    else:
        backend.file_index += 1
    with pytest.raises(WindowsProcessIdentityError, match="does not match"):
        inspector.verify(321, expected)


def test_process_identity_rejects_reparse_point_image_and_closes_process():
    backend = FakeProcessBackend()
    backend.reparse = True
    inspector = WindowsProcessIdentityInspector(backend)
    with pytest.raises(WindowsProcessIdentityError, match="reparse"):
        inspector.inspect(321)
    assert backend.closed == [{"pid": 321}]


@pytest.mark.parametrize("pid", [0, -1, True, "321"])
def test_process_identity_rejects_invalid_pid(pid):
    inspector = WindowsProcessIdentityInspector(FakeProcessBackend())
    with pytest.raises(WindowsProcessIdentityError, match="positive"):
        inspector.inspect(pid)


def test_process_identity_verification_rejects_wrong_record_type():
    inspector = WindowsProcessIdentityInspector(FakeProcessBackend())
    with pytest.raises(WindowsProcessIdentityError, match="Expected"):
        inspector.verify(321, object())


@pytest.mark.skipif(os.name != "nt", reason="native Windows process identity integration")
def test_native_windows_process_identity_inspects_and_verifies_current_process():
    inspector = WindowsProcessIdentityInspector()
    identity = inspector.inspect(os.getpid())
    assert identity.pid == os.getpid()
    assert identity.creation_time_100ns > 0
    assert identity.image_path
    assert identity.image_volume_serial >= 0
    assert identity.image_file_index >= 0
    assert inspector.verify(os.getpid(), identity) == identity
    changed = WindowsProcessIdentity(
        pid=identity.pid,
        creation_time_100ns=identity.creation_time_100ns + 1,
        image_path=identity.image_path,
        image_volume_serial=identity.image_volume_serial,
        image_file_index=identity.image_file_index,
    )
    with pytest.raises(WindowsProcessIdentityError, match="does not match"):
        inspector.verify(os.getpid(), changed)
