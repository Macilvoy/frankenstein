from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from integrations.windows_acl_handles import WindowsDirectoryIdentity
from integrations.windows_process_identity import WindowsProcessIdentity
from integrations.windows_supervisor_manifest_factory import (
    SupervisorManifestBuildError,
    build_supervisor_manifest,
)


class Inspector:
    def __init__(self):
        self.calls = []
    def inspect(self, pid):
        self.calls.append(pid)
        return WindowsProcessIdentity(
            pid=pid,
            creation_time_100ns=638000000000000000 + pid,
            image_path=r"C:\\Tools\\hermes.exe",
            image_volume_serial=7,
            image_file_index=1000 + pid,
        )


def test_manifest_factory_inspects_both_processes_and_stores_only_argv_digest(tmp_path):
    inspector = Inspector()
    manifest = build_supervisor_manifest(
        inspector=inspector,
        supervisor_pid=10,
        child_pid=20,
        command=["hermes", "chat", "-q", "private prompt"],
        working_directory=Path(r"C:\\work"),
        working_directory_identity=WindowsDirectoryIdentity(8, 99),
        execution_id="exec-1",
        supervisor_instance_id="supervisor-1",
        endpoint_id="a" * 32,
        output_relative_path="output/exec-1.spool",
        output_limit_bytes=10000,
        task_id="task-1",
        attempt_id="attempt-1",
        harness_id="hermes",
        worker_id="worker-1",
    )
    encoded = manifest.to_json()
    assert inspector.calls == [10, 20]
    assert b"private prompt" not in encoded
    assert manifest.argv_sha256 == hashlib.sha256(
        b'["hermes","chat","-q","private prompt"]'
    ).hexdigest()
    assert manifest.supervisor_created_at_ns == (638000000000000010 * 100)
    assert manifest.child_pid == 20


def test_manifest_factory_rejects_inspector_pid_mismatch():
    class WrongPidInspector:
        def inspect(self, pid):
            return WindowsProcessIdentity(
                pid=pid + 1, creation_time_100ns=1, image_path=r"C:\\app.exe",
                image_volume_serial=1, image_file_index=2,
            )
    with pytest.raises(SupervisorManifestBuildError, match="PID"):
        build_supervisor_manifest(
            inspector=WrongPidInspector(), supervisor_pid=1, child_pid=2,
            command=["app"], working_directory=Path(r"C:\\work"),
            working_directory_identity=WindowsDirectoryIdentity(1, 1),
            execution_id="exec", supervisor_instance_id="sup",
            endpoint_id="a" * 32, output_relative_path="out.bin",
            output_limit_bytes=100, task_id="task", attempt_id="attempt",
            harness_id="hermes", worker_id="worker",
        )


def test_manifest_factory_rejects_invalid_command():
    with pytest.raises(SupervisorManifestBuildError, match="Command"):
        build_supervisor_manifest(
            inspector=Inspector(), supervisor_pid=1, child_pid=2,
            command=["app", "\\x00"], working_directory=Path(r"C:\\work"),
            working_directory_identity=WindowsDirectoryIdentity(1, 1),
            execution_id="exec", supervisor_instance_id="sup",
            endpoint_id="a" * 32, output_relative_path="out.bin",
            output_limit_bytes=100, task_id="task", attempt_id="attempt",
            harness_id="hermes", worker_id="worker",
        )
