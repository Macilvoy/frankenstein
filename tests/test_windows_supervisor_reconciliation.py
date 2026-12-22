from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from core.orchestrator.database import DatabaseRuntime, DatabaseSettings
from integrations.windows_supervisor_reconciliation import (
    PostgresSupervisorReconciliationStore,
    SupervisorReconciliationError,
)


TASK = "11111111-1111-4111-8111-111111111111"
ATTEMPT = "22222222-2222-4222-8222-222222222222"
EXECUTION = "supervisor-execution-01"
DIGEST = "a" * 64


class FakeCursor:
    def __init__(self, state):
        self.state = state
        self.row = None

    def execute(self, sql, params=()):
        normalized = " ".join(sql.split())
        if normalized.startswith("SELECT t.status"):
            self.row = self.state["identity"]
        elif normalized.startswith("INSERT INTO"):
            self.state["insert_params"] = params
            if self.state["ack"] is None:
                self.state["ack"] = (
                    params[1], params[2], params[3], params[4], params[5]
                )
        elif normalized.startswith("SELECT task_id"):
            self.row = self.state["ack"]
        else:
            raise AssertionError(f"Unexpected SQL: {normalized}")

    def fetchone(self):
        return self.row


class FakeConnection:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    @contextmanager
    def cursor(self):
        yield FakeCursor(self.state)


def make_store(*, identity=None, ack=None):
    state = {
        "identity": identity or ("completed", ATTEMPT, "succeeded", EXECUTION),
        "ack": ack,
        "insert_params": None,
    }
    settings = DatabaseSettings(
        backend="postgresql",
        schema="public",
        connection_profile="test",
    )
    database = DatabaseRuntime(
        settings,
        lambda _settings, *, purpose: FakeConnection(state),
    )
    return PostgresSupervisorReconciliationStore(database), state


def persist(store):
    return store.persist_terminal_ack(
        execution_id=EXECUTION,
        task_id=TASK,
        attempt_id=ATTEMPT,
        journal_sequence=4,
        journal_sha256=DIGEST,
        capture_sequence=19,
    )


def test_persist_terminal_ack_binds_authenticated_tail_to_current_terminal_attempt():
    store, state = make_store()

    assert persist(store) is True
    assert state["insert_params"] == (
        EXECUTION, TASK, ATTEMPT, 4, DIGEST, 19
    )


def test_persist_terminal_ack_is_idempotent_for_exact_existing_record():
    existing = (TASK, ATTEMPT, 4, DIGEST, 19)
    store, state = make_store(ack=existing)

    assert persist(store) is True
    assert state["ack"] == existing


@pytest.mark.parametrize(
    "identity",
    [
        ("running", ATTEMPT, "succeeded", EXECUTION),
        ("completed", ATTEMPT, "running", EXECUTION),
        ("completed", "33333333-3333-4333-8333-333333333333", "succeeded", EXECUTION),
        ("completed", ATTEMPT, "succeeded", "another-execution"),
    ],
)
def test_persist_terminal_ack_rejects_nonterminal_or_mismatched_database_identity(identity):
    store, state = make_store(identity=identity)

    with pytest.raises(SupervisorReconciliationError):
        persist(store)

    assert state["insert_params"] is None


def test_persist_terminal_ack_rejects_conflicting_existing_record():
    existing = (TASK, ATTEMPT, 3, DIGEST, 19)
    store, state = make_store(ack=existing)

    with pytest.raises(SupervisorReconciliationError, match="Conflicting"):
        persist(store)


@pytest.mark.parametrize(
    "overrides",
    [
        {"journal_sequence": 0},
        {"journal_sha256": "A" * 64},
        {"capture_sequence": -1},
        {"task_id": "not-a-uuid"},
    ],
)
def test_persist_terminal_ack_validates_durable_identity_fields(overrides):
    store, _ = make_store()
    values = {
        "execution_id": EXECUTION,
        "task_id": TASK,
        "attempt_id": ATTEMPT,
        "journal_sequence": 4,
        "journal_sha256": DIGEST,
        "capture_sequence": 19,
    }
    values.update(overrides)

    with pytest.raises(ValueError):
        store.persist_terminal_ack(**values)
