from __future__ import annotations

import os
from pathlib import Path

import pytest

from integrations.windows_process_supervision import SupervisorManifest
from integrations.windows_supervisor_capture import RedactedOutputSpool
from integrations.windows_supervisor_spool import WindowsSupervisorSpoolStore


DIRECTORY_DACL = "D:P(A;;FA;;;S-1-5-18)"
FILE_DACL = "D:P(A;;FA;;;S-1-5-18)"


class Handle:
    def __init__(self, path: Path, dacl: str):
        self.path = path
        self.dacl = dacl
        self.closed = False

    def close(self):
        self.closed = True


class Adapter:
    def handle_is_directory(self, handle):
        return handle.path.is_dir()

    def handle_is_reparse_point(self, handle):
        return handle.path.is_symlink()

    def handle_identity(self, handle):
        stat = handle.path.stat()
        return stat.st_dev, stat.st_ino

    def read_handle_dacl_sddl(self, handle):
        return handle.dacl

    def open_directory_child_readonly(self, parent, name):
        return Handle(parent.path / name, parent.dacl)

    def open_file_child(self, parent, name, *, desired_access):
        assert desired_access > 0
        return Handle(parent.path / name, FILE_DACL)

    def file_handle_is_reparse_point(self, handle):
        return handle.path.is_symlink()

    def file_handle_is_regular(self, handle):
        return handle.path.is_file()

    def read_file_handle_dacl_sddl(self, handle):
        return handle.dacl

    def file_handle_open_fd(self, handle, flags):
        return os.open(handle.path, flags)


def make_manifest(*, capture_sequence=1, state="terminal", path="exec-1/output.redacted"):
    return SupervisorManifest(
        execution_id="exec-1",
        supervisor_instance_id="supervisor-1",
        endpoint_id="pipe-1",
        supervisor_pid=100,
        supervisor_created_at_ns=1000,
        child_pid=200,
        child_created_at_ns=2000,
        executable_path=r"C:\Program Files\Hermes\hermes.exe",
        executable_file_id="a" * 64,
        argv_sha256="b" * 64,
        working_directory_file_id="c" * 64,
        output_relative_path=path,
        output_limit_bytes=4096,
        capture_sequence=capture_sequence,
        task_id="task-1",
        attempt_id="attempt-1",
        harness_id="hermes",
        worker_id="worker-1",
        state=state,
    )


def write_completed_spool(path: Path, payload=b"redacted output"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w+b") as stream:
        capture = RedactedOutputSpool(stream, type("Redactor", (), {
            "feed_bytes": staticmethod(lambda raw: raw.decode("utf-8")),
            "flush": staticmethod(lambda: ""),
            "abort": staticmethod(lambda: None),
        })())
        capture.feed(payload)
        capture.finish()


def make_store(root: Path, *, file_dacl=FILE_DACL):
    root_handle = Handle(root, DIRECTORY_DACL)
    store = WindowsSupervisorSpoolStore(
        Adapter(),
        root_handle,
        expected_directory_identity=(root.stat().st_dev, root.stat().st_ino),
        expected_directory_dacl_sddl=DIRECTORY_DACL,
        expected_file_dacl_sddl=file_dacl,
    )
    return store, root_handle


def test_spool_store_opens_manifest_relative_completed_spool_read_only(tmp_path):
    write_completed_spool(tmp_path / "exec-1" / "output.redacted")
    store, root_handle = make_store(tmp_path)

    capture = store.open_completed(make_manifest())
    try:
        assert capture.terminal
        assert capture.capture_sequence == 1
        assert capture.read_after(0, max_bytes=1024).payload == b"redacted output"
    finally:
        capture.close()

    assert root_handle.closed is False


def test_spool_store_recovers_final_sequence_from_footer_not_initial_manifest(tmp_path):
    write_completed_spool(tmp_path / "exec-1" / "output.redacted")
    store, _ = make_store(tmp_path)

    # A create-once manifest is persisted before launch and cannot be rewritten
    # with the final capture sequence after the child exits.
    capture = store.open_completed(make_manifest(capture_sequence=0))
    try:
        assert capture.capture_sequence == 1
        assert capture.read_after(0, max_bytes=1024).payload == b"redacted output"
    finally:
        capture.close()


def test_spool_store_accepts_immutable_starting_manifest_for_completed_spool(tmp_path):
    write_completed_spool(tmp_path / "exec-1" / "output.redacted")
    store, _ = make_store(tmp_path)

    capture = store.open_completed(make_manifest(state="starting"))
    try:
        assert capture.terminal
        assert capture.capture_sequence == 1
    finally:
        capture.close()


def test_spool_store_rejects_wrong_file_dacl(tmp_path):
    write_completed_spool(tmp_path / "exec-1" / "output.redacted")
    store, _ = make_store(tmp_path, file_dacl="D:P(A;;FA;;;S-1-5-19)")

    with pytest.raises(Exception, match="DACL"):
        store.open_completed(make_manifest())


def test_spool_store_rejects_missing_or_escaping_manifest_path(tmp_path):
    store, _ = make_store(tmp_path)
    with pytest.raises(Exception, match="below the supervision root"):
        store.open_completed(make_manifest(path="../output.redacted"))
