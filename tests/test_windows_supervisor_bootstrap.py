from __future__ import annotations

import json
import uuid

import pytest

from integrations.windows_supervisor_bootstrap import (
    MAX_BOOTSTRAP_BYTES,
    SupervisorBootstrapError,
    SupervisorBootstrapReady,
    SupervisorBootstrapRequest,
)


def make_request(**overrides):
    values = {
        "nonce": str(uuid.uuid4()),
        "parent_pid": 1234,
        "task_id": "11111111-1111-4111-8111-111111111111",
        "attempt_id": "22222222-2222-4222-8222-222222222222",
        "harness_id": "hermes",
        "worker_id": "frankenstein-worker-01",
        "root_id": "worker-supervision-root",
        "command": (r"C:\\Tools\\hermes.exe", "--prompt", "private prompt"),
        "working_directory": r"C:\\Projects\\TrendScope",
        "environment": {"PATH": r"C:\\Windows", "API_TOKEN": "ephemeral-secret"},
        "output_limit_bytes": 1_000_000,
        "redaction_profile": "hermes-default",
        "redaction_material": {"api-token": "ephemeral-secret"},
    }
    values.update(overrides)
    return SupervisorBootstrapRequest(**values)


def test_bootstrap_request_round_trips_ephemeral_launch_inputs():
    request = make_request()

    restored = SupervisorBootstrapRequest.from_json(request.to_json())

    assert restored == request
    assert b"ephemeral-secret" in request.to_json()
    assert len(request.to_json()) <= MAX_BOOTSTRAP_BYTES


@pytest.mark.parametrize(
    "raw",
    [
        b'{"version":1,"version":1}',
        b'{"version":NaN}',
        b"\xff",
        b"{",
    ],
)
def test_bootstrap_request_rejects_duplicate_nonfinite_and_invalid_json(raw):
    with pytest.raises(SupervisorBootstrapError):
        SupervisorBootstrapRequest.from_json(raw)


def test_bootstrap_request_rejects_unknown_missing_and_unsupported_fields():
    payload = json.loads(make_request().to_json())
    payload["extra"] = True
    with pytest.raises(SupervisorBootstrapError):
        SupervisorBootstrapRequest.from_json(json.dumps(payload).encode())

    del payload["extra"]
    del payload["root_id"]
    with pytest.raises(SupervisorBootstrapError):
        SupervisorBootstrapRequest.from_json(json.dumps(payload).encode())

    payload["root_id"] = "worker-supervision-root"
    payload["version"] = 2
    with pytest.raises(SupervisorBootstrapError):
        SupervisorBootstrapRequest.from_json(json.dumps(payload).encode())


def test_bootstrap_request_rejects_relative_paths_invalid_identity_and_nul():
    with pytest.raises(SupervisorBootstrapError):
        make_request(working_directory="relative\\path")
    with pytest.raises(SupervisorBootstrapError):
        make_request(harness_id="Hermes")
    with pytest.raises(SupervisorBootstrapError):
        make_request(command=("harness", "bad\x00arg"))
    with pytest.raises(SupervisorBootstrapError):
        make_request(environment={"BAD=KEY": "value"})


def test_bootstrap_request_rejects_bool_integer_fields_and_oversized_frame():
    with pytest.raises(SupervisorBootstrapError):
        make_request(parent_pid=True)
    with pytest.raises(SupervisorBootstrapError):
        make_request(output_limit_bytes=True)
    with pytest.raises(SupervisorBootstrapError):
        SupervisorBootstrapRequest.from_json(b"x" * (MAX_BOOTSTRAP_BYTES + 1))


def test_ready_ack_requires_matching_launch_nonce():
    nonce = str(uuid.uuid4())
    ready = SupervisorBootstrapReady(
        nonce=nonce,
        supervisor_pid=4321,
        execution_id=uuid.uuid4().hex,
        endpoint_id=uuid.uuid4().hex,
        capability=b"c" * 32,
    )

    assert SupervisorBootstrapReady.from_json(
        ready.to_json(), expected_nonce=nonce,
    ) == ready
    assert "c" * 32 not in repr(ready)
    with pytest.raises(SupervisorBootstrapError):
        SupervisorBootstrapReady.from_json(
            ready.to_json(), expected_nonce=str(uuid.uuid4()),
        )



def test_ready_rejects_capability_with_wrong_length():
    nonce = str(uuid.uuid4())
    with pytest.raises(SupervisorBootstrapError, match="32 bytes"):
        SupervisorBootstrapReady(
            nonce=nonce, supervisor_pid=4321,
            execution_id=uuid.uuid4().hex, endpoint_id=uuid.uuid4().hex,
            capability=b"short",
        )
