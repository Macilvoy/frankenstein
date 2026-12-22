from __future__ import annotations

import os
from dataclasses import replace
from uuid import uuid4

import pytest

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
