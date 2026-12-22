from __future__ import annotations

import os
from dataclasses import replace
from uuid import uuid4
from types import SimpleNamespace

import pytest

from integrations.contracts import HarnessExecutionRequest
from integrations.worker import HarnessWorker, HarnessWorkerError

from core.orchestrator.bootstrap import create_local_database_runtime
from core.orchestrator.database import DatabaseRuntime
from core.orchestrator.migrations import apply_migrations
from core.orchestrator.native_sessions import (
    native_session_scope_hash,
    NativeSessionAffinityRepository,
    NativeSessionAffinityConflict,
)




@pytest.fixture
def live_database():
    if os.environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1":
        pytest.skip("Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.")
    pytest.importorskip("psycopg")
    configured = create_local_database_runtime()
    schema = f"frank_aff_{uuid4().hex[:20]}"
    database = DatabaseRuntime(
        settings=replace(configured.settings, schema=schema),
        connection_factory=configured.connection_factory,
    )
    apply_migrations(database)
    try:
        yield database
    finally:
        with database.connect(purpose="orchestration.migrations") as connection:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def _scope(**overrides):
    values = {
        "affinity_key": "interactive-work",
        "project_id": "11111111-1111-4111-8111-111111111111",
        "checkout_id": "22222222-2222-4222-8222-222222222222",
        "harness_id": "hermes",
        "model_id": "provider/qwen4",
        "role_id": "implementer",
    }
    values.update(overrides)
    return values


def test_native_session_scope_hash_is_stable_and_hides_affinity_key():
    digest = native_session_scope_hash(**_scope())
    assert digest == native_session_scope_hash(**_scope())
    assert len(digest) == 64
    assert "interactive-work" not in digest


@pytest.mark.parametrize(
    "change",
    [
        {"project_id": "33333333-3333-4333-8333-333333333333"},
        {"checkout_id": "44444444-4444-4444-8444-444444444444"},
        {"harness_id": "omp"},
        {"model_id": "provider/other"},
        {"role_id": "reviewer"},
        {"affinity_key": "another-session"},
    ],
)
def test_native_session_scope_hash_isolated_by_every_scope_dimension(change):
    assert native_session_scope_hash(**_scope()) != native_session_scope_hash(
        **_scope(**change)
    )


def test_native_session_scope_hash_rejects_invalid_values():
    with pytest.raises(ValueError):
        native_session_scope_hash(**_scope(affinity_key=" "))
    assert native_session_scope_hash(**_scope(project_id="trendscope"))


@pytest.mark.skipif(
    __import__("os").environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)
def test_live_native_session_affinity_reserve_record_finish(live_database):
    repository = NativeSessionAffinityRepository(live_database)
    scope = _scope(project_id="trendscope")
    scope_hash = native_session_scope_hash(**scope)
    worker_id, task_id, attempt_id = "worker-affinity-test", str(uuid4()), str(uuid4())
    assert repository.reserve(
        **scope, worker_id=worker_id, task_id=task_id, attempt_id=attempt_id
    ) is None
    assert repository.reserve(
        **scope, worker_id=worker_id, task_id=task_id, attempt_id=attempt_id
    ) is None
    with pytest.raises(NativeSessionAffinityConflict):
        repository.reserve(
            **scope, worker_id="other-worker", task_id=str(uuid4()),
            attempt_id=str(uuid4())
        )
    repository.record_session_for_scope(
        scope_hash=scope_hash, worker_id=worker_id, task_id=task_id,
        attempt_id=attempt_id, native_session_id="native-session-001",
    )
    repository.finish_for_scope(
        scope_hash=scope_hash, worker_id=worker_id, task_id=task_id,
        attempt_id=attempt_id, terminal_confirmed=True,
    )
    assert repository.get(**scope).state == "available"
    assert repository.reserve(
        **scope, worker_id="worker-next", task_id=str(uuid4()),
        attempt_id=str(uuid4())
    ) == "native-session-001"


@pytest.mark.skipif(
    __import__("os").environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)
def test_live_terminal_affinity_without_session_id_is_quarantined(live_database):
    repository = NativeSessionAffinityRepository(live_database)
    scope = _scope(affinity_key="missing-session-id", project_id="trendscope")
    scope_hash = native_session_scope_hash(**scope)
    worker_id, task_id, attempt_id = "worker-affinity-test", str(uuid4()), str(uuid4())
    repository.reserve(
        **scope, worker_id=worker_id, task_id=task_id, attempt_id=attempt_id
    )

    repository.finish_for_scope(
        scope_hash=scope_hash, worker_id=worker_id, task_id=task_id,
        attempt_id=attempt_id, terminal_confirmed=True,
    )

    assert repository.get(**scope).state == "uncertain"
    with pytest.raises(NativeSessionAffinityConflict):
        repository.reserve(
            **scope, worker_id="worker-next", task_id=str(uuid4()),
            attempt_id=str(uuid4())
        )


@pytest.mark.skipif(
    __import__("os").environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)
@pytest.mark.parametrize("decision", ["reuse", "discard"])
def test_live_uncertain_affinity_requires_audited_explicit_reconciliation(
    live_database, decision
):
    repository = NativeSessionAffinityRepository(live_database)
    scope = _scope(affinity_key=f"reconcile-{decision}", project_id="trendscope")
    scope_hash = native_session_scope_hash(**scope)
    worker_id, task_id, attempt_id = "worker-before-restart", str(uuid4()), str(uuid4())
    repository.reserve(
        **scope, worker_id=worker_id, task_id=task_id, attempt_id=attempt_id
    )
    repository.record_session_for_scope(
        scope_hash=scope_hash, worker_id=worker_id, task_id=task_id,
        attempt_id=attempt_id, native_session_id="session-to-reconcile",
    )
    repository.finish_for_scope(
        scope_hash=scope_hash, worker_id=worker_id, task_id=task_id,
        attempt_id=attempt_id, terminal_confirmed=False,
    )

    with pytest.raises(NativeSessionAffinityConflict):
        repository.reserve(
            **scope, worker_id="worker-after-restart", task_id=str(uuid4()),
            attempt_id=str(uuid4())
        )

    repository.reconcile_for_scope(
        scope_hash=scope_hash,
        expected_native_session_id="session-to-reconcile",
        decision=decision,
        reconciled_by="operator@example.test",
        reason="Verified native harness state during controlled recovery.",
    )

    affinity = repository.get(**scope)
    assert affinity.state == "available"
    assert affinity.native_session_id == (
        "session-to-reconcile" if decision == "reuse" else None
    )
    with live_database.connect(purpose="native_session_affinity.get") as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                f'SELECT reconciled_by, reconciliation_reason '
                f'FROM "{live_database.settings.schema}".frank_native_session_affinities '
                "WHERE scope_hash = %s",
                (scope_hash,),
            )
            audit = cursor.fetchone()
    assert audit == (
        "operator@example.test",
        "Verified native harness state during controlled recovery.",
    )


@pytest.mark.skipif(
    __import__("os").environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)
def test_worker_reuses_native_session_across_sequential_tasks(live_database):
    repository = NativeSessionAffinityRepository(live_database)
    worker = object.__new__(HarnessWorker)
    worker._worker_id = "stable-worker"
    worker._native_session_affinities = repository

    def request(task_id, attempt_id):
        return HarnessExecutionRequest(
            task_id=task_id,
            attempt_id=attempt_id,
            role_id="implementer",
            prompt="Continue the same project work.",
            model_id="provider/qwen4",
            project_id="trendscope",
            checkout_id="22222222-2222-4222-8222-222222222222",
            metadata={
                "harness_id": "hermes",
                "model": "provider/qwen4",
                "native_session_affinity_key": "cross-task-work",
            },
        )

    first_task, first_attempt = str(uuid4()), str(uuid4())
    first = worker._prepare_native_session_request(
        request(first_task, first_attempt)
    )
    scope_hash = first.metadata["native_session_affinity_scope_hash"]
    worker._repository = SimpleNamespace(
        get_attempts=lambda task_id: [
            SimpleNamespace(
                id=first_attempt,
                metadata={
                    "native_session_affinity_scope_hash": scope_hash,
                    "native_session_id": "hermes-cross-task-session",
                },
            )
        ]
    )
    worker._finish_native_session_affinity(first_task, first_attempt)

    second = worker._prepare_native_session_request(
        request(str(uuid4()), str(uuid4()))
    )
    assert second.metadata["native_session_id"] == "hermes-cross-task-session"
    assert second.metadata["native_session_affinity_scope_hash"] == scope_hash


@pytest.mark.skipif(
    __import__("os").environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)
def test_live_native_session_affinity_uncertain_reservation_never_auto_reuses(live_database):
    repository = NativeSessionAffinityRepository(live_database)
    scope = _scope(affinity_key="uncertain-work")
    worker_id, task_id, attempt_id = "worker-affinity-test", str(uuid4()), str(uuid4())
    repository.reserve(
        **scope, worker_id=worker_id, task_id=task_id, attempt_id=attempt_id
    )
    repository.record_session(
        **scope, worker_id=worker_id, task_id=task_id, attempt_id=attempt_id,
        native_session_id="native-session-uncertain",
    )
    repository.finish(
        **scope, worker_id=worker_id, task_id=task_id, attempt_id=attempt_id,
        terminal_confirmed=False,
    )
    assert repository.get(**scope).state == "uncertain"
    with pytest.raises(NativeSessionAffinityConflict):
        repository.reserve(
            **scope, worker_id="worker-next", task_id=str(uuid4()),
            attempt_id=str(uuid4())
        )

@pytest.mark.skipif(
    __import__("os").environ.get("FRANKENSTEIN_POSTGRES_INTEGRATION") != "1",
    reason="Set FRANKENSTEIN_POSTGRES_INTEGRATION=1 to enable live PostgreSQL tests.",
)
def test_live_restarted_worker_preserves_affinity_owner_and_blocks_next_task(
    live_database,
):
    """A replacement worker may resume the same reservation, never steal it."""
    first_repository = NativeSessionAffinityRepository(live_database)
    scope = _scope(affinity_key="restart-owned-session", project_id="trendscope")
    scope_hash = native_session_scope_hash(**scope)
    worker_id = "stable-worker-after-restart"
    task_id, attempt_id = str(uuid4()), str(uuid4())

    def make_worker(repository):
        worker = object.__new__(HarnessWorker)
        worker._worker_id = worker_id
        worker._native_session_affinities = repository
        return worker

    def make_request(current_task_id, current_attempt_id):
        return HarnessExecutionRequest(
            task_id=current_task_id,
            attempt_id=current_attempt_id,
            role_id=scope["role_id"],
            prompt="Continue the same conversation.",
            model_id=scope["model_id"],
            project_id=scope["project_id"],
            checkout_id=scope["checkout_id"],
            metadata={
                "harness_id": scope["harness_id"],
                "model": scope["model_id"],
                "native_session_affinity_key": scope["affinity_key"],
            },
        )

    original_worker = make_worker(first_repository)
    original_request = original_worker._prepare_native_session_request(
        make_request(task_id, attempt_id)
    )
    first_repository.record_session_for_scope(
        scope_hash=scope_hash,
        worker_id=worker_id,
        task_id=task_id,
        attempt_id=attempt_id,
        native_session_id="persisted-session-before-worker-restart",
    )

    # A new repository and worker object model a fresh worker process after
    # restart. The same stable owner can idempotently reacquire its own attempt.
    restarted_repository = NativeSessionAffinityRepository(live_database)
    restarted_worker = make_worker(restarted_repository)
    resumed_request = restarted_worker._prepare_native_session_request(
        make_request(task_id, attempt_id)
    )
    assert resumed_request.metadata["native_session_id"] == (
        "persisted-session-before-worker-restart"
    )
    assert resumed_request.metadata["native_session_affinity_scope_hash"] == scope_hash

    # A different task cannot take the affinity while the original attempt
    # remains reserved, even when it runs under the same stable worker ID.
    with pytest.raises(HarnessWorkerError, match="reservation failed"):
        restarted_worker._prepare_native_session_request(
            make_request(str(uuid4()), str(uuid4()))
        )

    affinity = restarted_repository.get(**scope)
    assert affinity is not None
    assert affinity.state == "reserved"
    assert affinity.owner_worker_id == worker_id
    assert affinity.owner_task_id == task_id
    assert affinity.owner_attempt_id == attempt_id
    assert original_request.metadata["native_session_affinity_scope_hash"] == scope_hash

