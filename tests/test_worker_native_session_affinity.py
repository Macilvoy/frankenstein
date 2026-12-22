from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from integrations.contracts import HarnessExecutionRequest
from integrations.worker import HarnessWorker, HarnessWorkerError


class FakeAffinityRepository:
    def __init__(self, session_id=None):
        self.session_id = session_id
        self.reserve_calls = []
        self.record_calls = []
        self.finish_calls = []

    def reserve(self, **kwargs):
        self.reserve_calls.append(kwargs)
        return self.session_id

    def record_session_for_scope(self, **kwargs):
        self.record_calls.append(kwargs)

    def finish_for_scope(self, **kwargs):
        self.finish_calls.append(kwargs)


class FakeAttemptRepository:
    def __init__(self, metadata):
        self.attempt = SimpleNamespace(id=ATTEMPT_ID, metadata=metadata)

    def get_attempts(self, task_id):
        assert task_id == TASK_ID
        return [self.attempt]


TASK_ID = str(uuid4())
ATTEMPT_ID = str(uuid4())
PROJECT_ID = "trendscope"
CHECKOUT_ID = str(uuid4())


def make_request(metadata=None):
    return HarnessExecutionRequest(
        task_id=TASK_ID,
        attempt_id=ATTEMPT_ID,
        role_id="implementer",
        prompt="Continue the existing work.",
        model_id="provider/qwen4",
        project_id=PROJECT_ID,
        checkout_id=CHECKOUT_ID,
        metadata=metadata or {
            "harness_id": "hermes",
            "model": "provider/qwen4",
            "native_session_affinity_key": "trend-scope-work",
        },
    )


def make_worker(affinity_repository=None):
    worker = object.__new__(HarnessWorker)
    worker._worker_id = "worker-affinity"
    worker._native_session_affinities = affinity_repository
    return worker


def test_worker_reserves_and_injects_explicit_native_session_affinity():
    affinity = FakeAffinityRepository(session_id="hermes-session-42")
    worker = make_worker(affinity)

    request = worker._prepare_native_session_request(make_request())

    assert len(affinity.reserve_calls) == 1
    reservation = affinity.reserve_calls[0]
    assert reservation["affinity_key"] == "trend-scope-work"
    assert reservation["project_id"] == PROJECT_ID
    assert reservation["checkout_id"] == CHECKOUT_ID
    assert reservation["harness_id"] == "hermes"
    assert reservation["model_id"] == "provider/qwen4"
    assert reservation["role_id"] == "implementer"
    assert reservation["worker_id"] == "worker-affinity"
    assert reservation["task_id"] == TASK_ID
    assert reservation["attempt_id"] == ATTEMPT_ID

    assert request.metadata["native_session_id"] == "hermes-session-42"
    assert len(request.metadata["native_session_affinity_scope_hash"]) == 64
    assert "native_session_affinity_key" not in request.metadata


def test_worker_reserves_new_affinity_without_inventing_a_session_id():
    affinity = FakeAffinityRepository()
    worker = make_worker(affinity)

    request = worker._prepare_native_session_request(make_request())

    assert len(affinity.reserve_calls) == 1
    assert "native_session_id" not in request.metadata
    assert len(request.metadata["native_session_affinity_scope_hash"]) == 64


def test_worker_does_not_enable_affinity_without_explicit_key():
    worker = make_worker()
    request = make_request({
        "harness_id": "hermes",
        "model": "provider/qwen4",
    })

    assert worker._prepare_native_session_request(request) is request


def test_worker_fails_closed_when_affinity_is_requested_without_store():
    worker = make_worker()

    with pytest.raises(
        HarnessWorkerError,
        match="durable PostgreSQL affinity storage is unavailable",
    ):
        worker._prepare_native_session_request(make_request())


def test_worker_records_and_releases_only_after_terminal_attempt():
    scope_hash = "a" * 64
    affinity = FakeAffinityRepository()
    repository = FakeAttemptRepository({
        "native_session_affinity_scope_hash": scope_hash,
        "native_session_id": "omp-session-42",
    })
    worker = make_worker(affinity)
    worker._repository = repository

    worker._finish_native_session_affinity(TASK_ID, ATTEMPT_ID)

    assert affinity.record_calls == [{
        "scope_hash": scope_hash,
        "worker_id": "worker-affinity",
        "task_id": TASK_ID,
        "attempt_id": ATTEMPT_ID,
        "native_session_id": "omp-session-42",
    }]
    assert affinity.finish_calls == [{
        "scope_hash": scope_hash,
        "worker_id": "worker-affinity",
        "task_id": TASK_ID,
        "attempt_id": ATTEMPT_ID,
        "terminal_confirmed": True,
    }]


def test_worker_quarantines_affinity_when_terminal_attempt_has_no_session_id():
    scope_hash = "b" * 64
    affinity = FakeAffinityRepository()
    repository = FakeAttemptRepository({
        "native_session_affinity_scope_hash": scope_hash,
    })
    worker = make_worker(affinity)
    worker._repository = repository

    worker._finish_native_session_affinity(TASK_ID, ATTEMPT_ID)

    assert affinity.record_calls == []
    assert affinity.finish_calls[0]["terminal_confirmed"] is True
