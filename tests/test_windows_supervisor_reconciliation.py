from contextlib import contextmanager
from dataclasses import replace
from types import SimpleNamespace

import pytest

from core.orchestrator.database import DatabaseRuntime, DatabaseSettings
from integrations.windows_supervisor_reconciliation import (
    PostgresSupervisorReconciliationStore,
    SupervisorReconciliationError,
    build_supervisor_terminal_ack_callback,
    reconcile_completed_supervisor_execution,
    reconcile_completed_supervisor_from_root,
)
from integrations.windows_process_supervision import SupervisorJournalRecord, SupervisorManifest
from integrations.windows_supervisor_capture import RedactedOutputSpool
import tempfile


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
            if "frank_supervisor_reconciliations" in normalized:
                self.row = self.state.get("ack_identity")
            else:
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


def test_has_terminal_ack_confirms_only_matching_current_terminal_execution():
    store, state = make_store()
    state["ack_identity"] = ("completed", ATTEMPT, "succeeded", EXECUTION, TASK, ATTEMPT)

    assert store.has_terminal_ack(
        execution_id=EXECUTION, task_id=TASK, attempt_id=ATTEMPT,
    ) is True


def test_has_terminal_ack_rejects_mismatched_attempt_or_missing_evidence():
    store, state = make_store()
    state["ack_identity"] = ("completed", ATTEMPT, "succeeded", EXECUTION, TASK, "33333333-3333-4333-8333-333333333333")
    assert store.has_terminal_ack(
        execution_id=EXECUTION, task_id=TASK, attempt_id=ATTEMPT,
    ) is False
    state["ack_identity"] = None
    assert store.has_terminal_ack(
        execution_id=EXECUTION, task_id=TASK, attempt_id=ATTEMPT,
    ) is False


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



class PassThroughRedactor:
    def feed_bytes(self, value):
        return value.decode("utf-8")

    def flush(self):
        return ""

    def abort(self):
        pass


def test_terminal_ack_callback_binds_verified_journal_tail_and_finalized_capture():
    store = object.__new__(PostgresSupervisorReconciliationStore)
    calls = []
    store.persist_terminal_ack = lambda **kwargs: calls.append(kwargs) or True
    with tempfile.TemporaryFile(mode="w+b") as stream:
        capture = RedactedOutputSpool(stream, PassThroughRedactor())
        capture.feed(b"redacted output")
        capture.finish()
        record = SupervisorJournalRecord(
            execution_id=EXECUTION,
            sequence=4,
            previous_sha256="b" * 64,
            state="terminal",
        )
        callback = build_supervisor_terminal_ack_callback(
            store,
            verified_journal_record=record,
            journal_sha256=DIGEST,
            task_id=TASK,
            attempt_id=ATTEMPT,
            capture=capture,
        )
        assert callback() is True
        assert calls == [{
            "execution_id": EXECUTION,
            "task_id": TASK,
            "attempt_id": ATTEMPT,
            "journal_sequence": 4,
            "journal_sha256": DIGEST,
            "capture_sequence": capture.capture_sequence,
        }]


def test_terminal_ack_callback_rejects_nonterminal_journal_record():
    store = object.__new__(PostgresSupervisorReconciliationStore)
    with tempfile.TemporaryFile(mode="w+b") as stream:
        capture = RedactedOutputSpool(stream, PassThroughRedactor())
        capture.finish()
        with pytest.raises(SupervisorReconciliationError, match="Only a terminal"):
            build_supervisor_terminal_ack_callback(
                store,
                verified_journal_record=SupervisorJournalRecord(
                    execution_id=EXECUTION,
                    sequence=3,
                    previous_sha256="b" * 64,
                    state="running",
                ),
                journal_sha256=DIGEST,
                task_id=TASK,
                attempt_id=ATTEMPT,
                capture=capture,
            )



class FakeDiscoveredJournal:
    def __init__(self, record, digest=DIGEST):
        self.record = record
        self.digest = digest
        self.calls = []

    def discover(self, execution_id, *, capability):
        self.calls.append(("discover", execution_id, capability))
        return (self.record,)

    def record_digest(self, execution_id, *, sequence, capability):
        self.calls.append(("digest", execution_id, sequence, capability))
        return self.digest


def _completed_spool_stream():
    stream = tempfile.TemporaryFile(mode="w+b")
    spool = RedactedOutputSpool(stream, PassThroughRedactor())
    spool.feed(b"recovered redacted output")
    spool.finish()
    stream.seek(0)
    return stream


def test_restart_reconciliation_discovers_journal_recovers_spool_and_persists_ack():
    record = SupervisorJournalRecord(
        execution_id=EXECUTION,
        sequence=4,
        previous_sha256="b" * 64,
        state="terminal",
    )
    journal = FakeDiscoveredJournal(record)
    store = object.__new__(PostgresSupervisorReconciliationStore)
    calls = []
    store.persist_terminal_ack = lambda **kwargs: calls.append(kwargs) or True
    capability = b"c" * 32

    with _completed_spool_stream() as stream:
        recovered = reconcile_completed_supervisor_execution(
            journal_store=journal,
            reconciliation_store=store,
            execution_id=EXECUTION,
            capability=capability,
            task_id=TASK,
            attempt_id=ATTEMPT,
            spool_stream=stream,
        )

        assert recovered.acknowledged is True
        assert recovered.execution_id == EXECUTION
        assert recovered.journal_sequence == 4
        assert recovered.journal_sha256 == DIGEST
        assert recovered.capture.terminal is True
        assert recovered.capture.capture_sequence == 1
        assert recovered.capture.read_after(0, max_bytes=1024).payload == b"recovered redacted output"
        assert journal.calls == [
            ("discover", EXECUTION, capability),
            ("digest", EXECUTION, 4, capability),
        ]
        assert calls == [{
            "execution_id": EXECUTION,
            "task_id": TASK,
            "attempt_id": ATTEMPT,
            "journal_sequence": 4,
            "journal_sha256": DIGEST,
            "capture_sequence": 1,
        }]


def test_restart_reconciliation_rejects_nonterminal_journal_before_opening_spool():
    record = SupervisorJournalRecord(
        execution_id=EXECUTION,
        sequence=3,
        previous_sha256="b" * 64,
        state="running",
    )
    journal = FakeDiscoveredJournal(record)
    store = object.__new__(PostgresSupervisorReconciliationStore)
    store.persist_terminal_ack = lambda **kwargs: pytest.fail("must not acknowledge")
    with _completed_spool_stream() as stream:
        with pytest.raises(SupervisorReconciliationError, match="not reached terminal"):
            reconcile_completed_supervisor_execution(
                journal_store=journal,
                reconciliation_store=store,
                execution_id=EXECUTION,
                capability=b"c" * 32,
                task_id=TASK,
                attempt_id=ATTEMPT,
                spool_stream=stream,
            )
    assert [call[0] for call in journal.calls] == ["discover"]


class FakeManifestStore:
    def __init__(self, manifest):
        self.manifest = manifest
        self.calls = []

    def load(self, execution_id, *, capability):
        self.calls.append((execution_id, capability))
        return self.manifest


class FakeSpoolStore:
    def __init__(self):
        self.streams = []
        self.opened = []

    def open_completed(self, manifest):
        self.opened.append(manifest)
        stream = _completed_spool_stream()
        self.streams.append(stream)
        return RedactedOutputSpool.open_completed(stream)


def _terminal_manifest():
    return SupervisorManifest(
        execution_id=EXECUTION,
        supervisor_instance_id="supervisor-1",
        endpoint_id="pipe-1",
        supervisor_pid=100,
        supervisor_created_at_ns=1000,
        child_pid=200,
        child_created_at_ns=2000,
        executable_path=r"C:\\Program Files\\Hermes\\hermes.exe",
        executable_file_id="a" * 64,
        argv_sha256="b" * 64,
        working_directory_file_id="c" * 64,
        output_relative_path="exec-1/output.redacted",
        output_limit_bytes=4096,
        capture_sequence=0,
        task_id=TASK,
        attempt_id=ATTEMPT,
        harness_id="hermes",
        worker_id="worker-1",
        state="starting",
    )


def test_root_reconciliation_loads_authenticated_manifest_and_opens_trusted_spool():
    record = SupervisorJournalRecord(
        execution_id=EXECUTION, sequence=4,
        previous_sha256="b" * 64, state="terminal",
    )
    journal = FakeDiscoveredJournal(record)
    manifest = _terminal_manifest()
    manifest_store = FakeManifestStore(manifest)
    spool_store = FakeSpoolStore()
    store = object.__new__(PostgresSupervisorReconciliationStore)
    calls = []
    store.persist_terminal_ack = lambda **kwargs: calls.append(kwargs) or True
    capability = b"c" * 32

    recovered = reconcile_completed_supervisor_from_root(
        journal_store=journal,
        manifest_store=manifest_store,
        spool_store=spool_store,
        reconciliation_store=store,
        execution_id=EXECUTION,
        capability=capability,
        task_id=TASK,
        attempt_id=ATTEMPT,
    )
    try:
        assert recovered.acknowledged
        assert manifest_store.calls == [(EXECUTION, capability)]
        assert spool_store.opened == [manifest]
        assert recovered.capture.capture_sequence == 1
        assert len(calls) == 1
    finally:
        recovered.capture.close()


def test_root_reconciliation_rejects_mutated_manifest_checkpoint_before_spool_open():
    manifest = _terminal_manifest()
    manifest = replace(manifest, state="terminal")
    manifest_store = FakeManifestStore(manifest)
    spool_store = FakeSpoolStore()
    journal = FakeDiscoveredJournal(SupervisorJournalRecord(
        execution_id=EXECUTION, sequence=4,
        previous_sha256="b" * 64, state="terminal",
    ))
    store = object.__new__(PostgresSupervisorReconciliationStore)
    store.persist_terminal_ack = lambda **kwargs: pytest.fail("must not acknowledge")

    with pytest.raises(SupervisorReconciliationError, match="initial manifest"):
        reconcile_completed_supervisor_from_root(
            journal_store=journal,
            manifest_store=manifest_store,
            spool_store=spool_store,
            reconciliation_store=store,
            execution_id=EXECUTION,
            capability=b"c" * 32,
            task_id=TASK,
            attempt_id=ATTEMPT,
        )
    assert spool_store.opened == []


def test_root_reconciliation_rejects_manifest_task_binding_before_spool_open():
    manifest = _terminal_manifest()
    manifest_store = FakeManifestStore(manifest)
    spool_store = FakeSpoolStore()
    journal = FakeDiscoveredJournal(SupervisorJournalRecord(
        execution_id=EXECUTION, sequence=4,
        previous_sha256="b" * 64, state="terminal",
    ))
    store = object.__new__(PostgresSupervisorReconciliationStore)
    store.persist_terminal_ack = lambda **kwargs: pytest.fail("must not acknowledge")

    with pytest.raises(SupervisorReconciliationError, match="does not match"):
        reconcile_completed_supervisor_from_root(
            journal_store=journal,
            manifest_store=manifest_store,
            spool_store=spool_store,
            reconciliation_store=store,
            execution_id=EXECUTION,
            capability=b"c" * 32,
            task_id="33333333-3333-4333-8333-333333333333",
            attempt_id=ATTEMPT,
        )
    assert spool_store.opened == []


def test_supervisor_reconciliation_error_exposes_only_stable_reason_code():
    from integrations.windows_supervisor_reconciliation import SupervisorReconciliationError

    error = SupervisorReconciliationError(
        "Task/attempt identity does not exist.", code="task_attempt_missing",
    )
    assert error.code == "task_attempt_missing"
    with pytest.raises(ValueError, match="Invalid supervisor reconciliation error code"):
        SupervisorReconciliationError("unsafe", code="arbitrary-detail")


def test_has_terminal_ack_accepts_waiting_task_with_terminal_current_attempt():
    store, state = make_store()
    state["ack_identity"] = ("waiting", ATTEMPT, "succeeded", EXECUTION, TASK, ATTEMPT)

    assert store.has_terminal_ack(
        execution_id=EXECUTION, task_id=TASK, attempt_id=ATTEMPT,
    ) is True


def test_persist_terminal_ack_accepts_waiting_task_with_terminal_current_attempt():
    store, state = make_store(
        identity=("waiting", ATTEMPT, "succeeded", EXECUTION),
    )

    assert persist(store) is True
    assert state["insert_params"] == (
        EXECUTION, TASK, ATTEMPT, 4, DIGEST, 19
    )
