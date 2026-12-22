import json

import pytest

from integrations.windows_process_supervision import (
    MAX_MANIFEST_BYTES,
    SupervisorManifest,
    SupervisorManifestError,
)

DIGEST = "a" * 64


def manifest(**changes):
    values = {
        "execution_id": "exec-1",
        "supervisor_instance_id": "supervisor-1",
        "endpoint_id": "pipe-1",
        "supervisor_pid": 100,
        "supervisor_created_at_ns": 1_000_000,
        "child_pid": 200,
        "child_created_at_ns": 2_000_000,
        "executable_path": r"C:\Program Files\Hermes\hermes.exe",
        "executable_file_id": DIGEST,
        "argv_sha256": DIGEST,
        "working_directory_file_id": DIGEST,
        "output_relative_path": "exec-1/output.redacted",
        "output_limit_bytes": 1_000_000,
        "capture_sequence": 0,
        "task_id": "task-1",
        "attempt_id": "attempt-1",
        "harness_id": "hermes",
        "worker_id": "worker-1",
    }
    values.update(changes)
    return SupervisorManifest(**values)


def test_manifest_round_trip_is_canonical_and_non_secret():
    value = manifest()
    encoded = value.to_json()
    decoded = SupervisorManifest.from_json(encoded)
    assert decoded == value
    assert encoded == decoded.to_json()
    assert b"prompt" not in encoded
    assert b"credential" not in encoded


@pytest.mark.parametrize("path", [
    "../escape.log", r"..\escape.log", r"C:\outside.log",
    "/root/output.log", "exec/../outside.log", "exec//output.log",
])
def test_manifest_rejects_output_path_escape(path):
    with pytest.raises(SupervisorManifestError):
        manifest(output_relative_path=path)


@pytest.mark.parametrize("path", [
    "hermes.exe", r"\relative\hermes.exe", "",
])
def test_manifest_requires_absolute_windows_executable(path):
    with pytest.raises(SupervisorManifestError):
        manifest(executable_path=path)


def test_manifest_rejects_duplicate_json_keys():
    encoded = manifest().to_json().decode()
    duplicated = encoded[:-1] + ',"worker_id":"attacker"}'
    with pytest.raises(SupervisorManifestError, match="duplicate"):
        SupervisorManifest.from_json(duplicated)


def test_manifest_rejects_unknown_or_missing_fields():
    value = json.loads(manifest().to_json())
    value["raw_prompt"] = "must never be persisted"
    with pytest.raises(SupervisorManifestError, match="missing or unknown"):
        SupervisorManifest.from_json(json.dumps(value))
    del value["raw_prompt"]
    del value["worker_id"]
    with pytest.raises(SupervisorManifestError, match="missing or unknown"):
        SupervisorManifest.from_json(json.dumps(value))


@pytest.mark.parametrize("changes", [
    {"supervisor_pid": True},
    {"child_created_at_ns": 0},
    {"capture_sequence": -1},
    {"output_limit_bytes": 0},
    {"argv_sha256": "not-a-digest"},
    {"state": "attached"},
])
def test_manifest_rejects_invalid_identity_and_state(changes):
    with pytest.raises(SupervisorManifestError):
        manifest(**changes)


def test_manifest_rejects_oversized_input():
    with pytest.raises(SupervisorManifestError, match="size limit"):
        SupervisorManifest.from_json(b" " * (MAX_MANIFEST_BYTES + 1))
