from contextlib import contextmanager
import hashlib
from datetime import datetime, timezone
from pathlib import Path

import pytest

from core.credentials.authorization import CredentialAuthorizationRequest, CredentialAuthorizer
from core.credentials.policy_config import load_credential_policies
from core.orchestrator.bootstrap import _ALLOWED_OPERATIONS
from core.orchestrator.database import DatabaseRuntime, DatabaseSettings
from integrations.windows_supervisor_output_store import (
    PostgresSupervisorOutputStore,
    SupervisorOutputStoreError,
)


class _Cursor:
    def __init__(self, database):
        self.database = database
        self.one = None
        self.all = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def execute(self, sql, params=()):
        normalized = " ".join(sql.split()).lower()
        if normalized.startswith("select pg_advisory_xact_lock"):
            return
        if normalized.startswith("select payload_sha256"):
            self.one = next(
                ((digest, payload) for sequence, payload, digest in self.database.rows
                 if sequence == params[1]),
                None,
            )
        elif normalized.startswith("select coalesce(max(through_sequence)"):
            self.one = (
                max((row[0] for row in self.database.rows), default=0),
                sum(len(row[1]) for row in self.database.rows),
            )
        elif normalized.startswith("insert into"):
            execution_id, sequence, payload, digest = params
            assert execution_id == "execution-1"
            self.database.rows.append((sequence, payload, digest))
        elif normalized.startswith("select through_sequence"):
            self.all = [
                (sequence, payload, digest)
                for sequence, payload, digest in sorted(self.database.rows)
            ]
        else:
            raise AssertionError(f"Unexpected SQL: {normalized}")

    def fetchone(self):
        return self.one

    def fetchall(self):
        return self.all


class _Connection:
    def __init__(self, database):
        self.database = database

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def cursor(self):
        return _Cursor(self.database)


class _Database:
    def __init__(self):
        self.rows = []
        self.runtime = DatabaseRuntime(
            DatabaseSettings("postgresql", "public", "pg0"),
            lambda _settings, *, purpose: _Connection(self),
        )


def test_output_store_persists_batches_and_restores_cursor_and_bytes():
    database = _Database()
    store = PostgresSupervisorOutputStore(database.runtime, "execution-1")

    assert store(b"first", 2) is True
    assert store(b"second", 5) is True

    assert store.next_sequence == 5
    assert store.output_bytes() == b"firstsecond"
    assert [item.through_sequence for item in store.load()] == [2, 5]


def test_output_store_replay_is_idempotent_only_for_identical_bytes():
    database = _Database()
    store = PostgresSupervisorOutputStore(database.runtime, "execution-1")

    assert store(b"redacted", 3) is True
    assert store(b"redacted", 3) is True
    assert len(database.rows) == 1

    with pytest.raises(SupervisorOutputStoreError, match="different bytes"):
        store(b"changed", 3)


def test_output_store_rejects_old_sequences_and_enforces_quota():
    database = _Database()
    store = PostgresSupervisorOutputStore(
        database.runtime, "execution-1", max_total_bytes=5,
    )

    assert store(b"1234", 4) is True
    with pytest.raises(SupervisorOutputStoreError, match="older"):
        store(b"old", 2)
    with pytest.raises(SupervisorOutputStoreError, match="quota"):
        store(b"xx", 5)


def test_output_store_detects_corrupt_persisted_payload():
    database = _Database()
    store = PostgresSupervisorOutputStore(database.runtime, "execution-1")
    database.rows.append((1, b"tampered", hashlib.sha256(b"original").hexdigest()))

    with pytest.raises(SupervisorOutputStoreError, match="integrity"):
        store.load()

@pytest.mark.parametrize("operation", [
    "supervisor.output_persist",
    "supervisor.output_recover",
    "supervisor.live_reconnect",
])
def test_installed_database_policy_authorizes_durable_supervisor_output_operations(
    operation,
):
    policies = load_credential_policies(
        Path(__file__).resolve().parents[1]
        / "config"
        / "credential-authorization-policy.json"
    )
    authorizer = CredentialAuthorizer(**policies)
    request = CredentialAuthorizationRequest(
        credential_id="pg0",
        execution_id="output-store-policy-test",
        role="system",
        harness="frankenstein",
        operation=operation,
        requester_id="frankenstein-local",
        requester_kind="system",
        project_id="frankenstein-system",
        task_id="frankenstein-orchestration",
    )

    assert operation in _ALLOWED_OPERATIONS
    assert authorizer.authorize(request).authorized is True

