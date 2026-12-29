"""Durable PostgreSQL reconciliation for authenticated Windows supervisors."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, BinaryIO
from uuid import UUID

from core.orchestrator.database import DatabaseRuntime
from integrations.windows_process_supervision import SupervisorJournalRecord, SupervisorManifest
from integrations.windows_supervisor_capture import RedactedOutputSpool


class SupervisorReconciliationError(RuntimeError):
    """Supervisor lifecycle cannot be reconciled with durable task state."""

    def __init__(self, message: str, *, code: str = "reconciliation_failed") -> None:
        super().__init__(message)
        if code not in {
            "task_attempt_missing", "attempt_not_current", "task_attempt_not_terminal",
            "execution_id_mismatch", "conflicting_ack", "capture_not_finalized",
            "reconciliation_failed",
        }:
            raise ValueError("Invalid supervisor reconciliation error code.")
        self.code = code


class PostgresSupervisorReconciliationStore:
    """Persist an idempotent acknowledgement only for the matching terminal attempt.

    The caller must first authenticate/discover the journal chain and finalize
    the task and attempt through the normal worker transaction. This store
    verifies that the execution ID is still attached to that current attempt,
    then durably binds the authenticated journal tail and captured output
    sequence to the terminal database state.
    """

    # WAITING is terminal for this attempt even though the task may resume later.
    _TERMINAL_TASKS = frozenset({"completed", "failed", "cancelled", "waiting"})
    _TERMINAL_ATTEMPTS = frozenset({"succeeded", "failed", "interrupted", "cancelled"})
    _SHA256 = re.compile(r"^[0-9a-f]{64}$")

    def __init__(self, database: DatabaseRuntime) -> None:
        if not isinstance(database, DatabaseRuntime):
            raise TypeError("database must be a DatabaseRuntime")
        schema = database.settings.schema
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid PostgreSQL schema identifier.")
        self.database = database
        self._table_prefix = '"' + schema + '".'

    def has_terminal_ack(
        self, *, execution_id: str, task_id: str, attempt_id: str,
    ) -> bool:
        """Confirm the supervisor's durable ACK after a possibly lost IPC response.

        This is evidence written by the supervisor's authenticated terminal
        callback, not a substitute for sending an ACK when no record exists.
        The current task/attempt and execution binding are rechecked atomically
        with the evidence lookup.
        """
        if not isinstance(execution_id, str) or not execution_id or len(execution_id) > 128:
            raise ValueError("Invalid execution ID.")
        try:
            task_uuid, attempt_uuid = UUID(str(task_id)), UUID(str(attempt_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("Task and attempt IDs must be UUIDs.") from exc
        tasks = self._table_prefix + "frank_tasks"
        attempts = self._table_prefix + "frank_execution_attempts"
        acks = self._table_prefix + "frank_supervisor_reconciliations"
        with self.database.connect(purpose="supervisor.terminal_ack") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT t.status, t.current_attempt_id, a.status,
                               a.metadata->>'harness_execution_id', r.task_id, r.attempt_id
                        FROM {tasks} AS t
                        JOIN {attempts} AS a ON a.task_id=t.id
                        JOIN {acks} AS r ON r.execution_id=%s
                        WHERE t.id=%s AND a.id=%s""",
                    (execution_id, str(task_uuid), str(attempt_uuid)),
                )
                row = cursor.fetchone()
        return bool(
            row is not None
            and row[0] in self._TERMINAL_TASKS
            and str(row[1]) == str(attempt_uuid)
            and row[2] in self._TERMINAL_ATTEMPTS
            and row[3] == execution_id
            and str(row[4]) == str(task_uuid)
            and str(row[5]) == str(attempt_uuid)
        )

    def persist_terminal_ack(
        self,
        *,
        execution_id: str,
        task_id: str,
        attempt_id: str,
        journal_sequence: int,
        journal_sha256: str,
        capture_sequence: int,
    ) -> bool:
        if not isinstance(execution_id, str) or not execution_id or len(execution_id) > 128:
            raise ValueError("Invalid execution ID.")
        try:
            task_uuid = UUID(str(task_id))
            attempt_uuid = UUID(str(attempt_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise ValueError("Task and attempt IDs must be UUIDs.") from exc
        if type(journal_sequence) is not int or journal_sequence <= 0:
            raise ValueError("Journal sequence must be positive.")
        if not isinstance(journal_sha256, str) or not self._SHA256.fullmatch(journal_sha256):
            raise ValueError("Journal digest must be lowercase SHA-256.")
        if type(capture_sequence) is not int or capture_sequence < 0:
            raise ValueError("Capture sequence must be non-negative.")

        tasks = self._table_prefix + "frank_tasks"
        attempts = self._table_prefix + "frank_execution_attempts"
        acks = self._table_prefix + "frank_supervisor_reconciliations"
        with self.database.connect(purpose="supervisor.terminal_ack") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT t.status, t.current_attempt_id, a.status,
                           a.metadata->>'harness_execution_id'
                    FROM {tasks} AS t
                    JOIN {attempts} AS a ON a.task_id = t.id
                    WHERE t.id = %s AND a.id = %s
                    FOR UPDATE OF t, a
                    """,
                    (str(task_uuid), str(attempt_uuid)),
                )
                row = cursor.fetchone()
                if row is None:
                    raise SupervisorReconciliationError(
                        "Task/attempt identity does not exist.", code="task_attempt_missing"
                    )
                task_status, current_attempt_id, attempt_status, persisted_execution_id = row
                if str(current_attempt_id) != str(attempt_uuid):
                    raise SupervisorReconciliationError(
                        "Attempt is no longer the task's current attempt.", code="attempt_not_current"
                    )
                if task_status not in self._TERMINAL_TASKS or attempt_status not in self._TERMINAL_ATTEMPTS:
                    raise SupervisorReconciliationError(
                        "Task and attempt must both be terminal before supervisor acknowledgement.", code="task_attempt_not_terminal"
                    )
                if persisted_execution_id != execution_id:
                    raise SupervisorReconciliationError(
                        "Execution ID does not match persisted attempt identity.", code="execution_id_mismatch"
                    )

                cursor.execute(
                    f"""
                    INSERT INTO {acks} (
                        execution_id, task_id, attempt_id, journal_sequence,
                        journal_sha256, capture_sequence
                    ) VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                    """,
                    (
                        execution_id, str(task_uuid), str(attempt_uuid),
                        journal_sequence, journal_sha256, capture_sequence,
                    ),
                )
                cursor.execute(
                    f"""
                    SELECT task_id, attempt_id, journal_sequence,
                           journal_sha256, capture_sequence
                    FROM {acks}
                    WHERE execution_id = %s
                    """,
                    (execution_id,),
                )
                stored = cursor.fetchone()
                expected = (
                    str(task_uuid), str(attempt_uuid), journal_sequence,
                    journal_sha256, capture_sequence,
                )
                if stored is None or (
                    str(stored[0]), str(stored[1]), stored[2], stored[3].strip(), stored[4]
                ) != expected:
                    raise SupervisorReconciliationError(
                        "Conflicting durable acknowledgement already exists.", code="conflicting_ack"
                    )
        return True



def build_supervisor_terminal_ack_callback(
    store: PostgresSupervisorReconciliationStore,
    *,
    verified_journal_record: SupervisorJournalRecord,
    journal_sha256: str,
    task_id: str,
    attempt_id: str,
    capture: RedactedOutputSpool,
):
    """Bind a verified terminal journal tail and finalized spool to DB acknowledgement.

    The caller is responsible for obtaining the record from a successful
    journal verify/discover operation. The callback is suitable for direct
    injection into WindowsSupervisorControlPlane.persist_terminal_ack.
    """
    if not isinstance(store, PostgresSupervisorReconciliationStore):
        raise TypeError("store must be a PostgresSupervisorReconciliationStore")
    if not isinstance(verified_journal_record, SupervisorJournalRecord):
        raise TypeError("verified_journal_record must be a SupervisorJournalRecord")
    if verified_journal_record.state != "terminal":
        raise SupervisorReconciliationError("Only a terminal journal record can be acknowledged.")
    if not isinstance(capture, RedactedOutputSpool):
        raise TypeError("capture must be a RedactedOutputSpool")
    if not isinstance(journal_sha256, str) or not store._SHA256.fullmatch(journal_sha256):
        raise ValueError("Journal digest must be lowercase SHA-256.")

    def persist() -> bool:
        if not capture.terminal or capture.failed:
            raise SupervisorReconciliationError(
                "Output capture must be finalized successfully before acknowledgement.", code="capture_not_finalized"
            )
        return store.persist_terminal_ack(
            execution_id=verified_journal_record.execution_id,
            task_id=task_id,
            attempt_id=attempt_id,
            journal_sequence=verified_journal_record.sequence,
            journal_sha256=journal_sha256,
            capture_sequence=capture.capture_sequence,
        )

    return persist


@dataclass(frozen=True, slots=True)
class RecoveredSupervisorAcknowledgement:
    """Authenticated terminal state and read-only output recovered after restart."""

    execution_id: str
    journal_sequence: int
    journal_sha256: str
    capture_sequence: int
    capture: RedactedOutputSpool
    acknowledged: bool


def reconcile_completed_supervisor_execution(
    *,
    journal_store: Any,
    reconciliation_store: PostgresSupervisorReconciliationStore,
    execution_id: str,
    capability: bytes,
    task_id: str,
    attempt_id: str,
    spool_stream: BinaryIO | None = None,
    spool_store: Any | None = None,
    manifest: SupervisorManifest | None = None,
    max_output_bytes: int = 1_000_000,
) -> RecoveredSupervisorAcknowledgement:
    """Recover a completed supervisor and durably acknowledge its terminal state.

    The caller must open spool_stream through the already-verified
    supervision-root directory handle and must have completed the worker's
    normal terminal task/attempt transaction before calling this function.
    This function authenticates the complete discovered journal, validates
    the completed redacted spool, obtains the digest from the journal store,
    and commits the idempotent PostgreSQL acknowledgement. It never resumes
    an incomplete spool or launches/reattaches a native process.
    """
    if not callable(getattr(journal_store, "discover", None)) or not callable(
        getattr(journal_store, "record_digest", None)
    ):
        raise TypeError("journal_store must provide discover() and record_digest()")
    if not isinstance(reconciliation_store, PostgresSupervisorReconciliationStore):
        raise TypeError("reconciliation_store must be a PostgresSupervisorReconciliationStore")
    if not isinstance(execution_id, str) or not execution_id:
        raise ValueError("execution_id is required")
    if not isinstance(capability, bytes) or len(capability) != 32:
        raise ValueError("A 256-bit execution capability is required.")

    records = journal_store.discover(execution_id, capability=capability)
    if not records:
        raise SupervisorReconciliationError("No authenticated supervisor journal was discovered.")
    tail = records[-1]
    if not isinstance(tail, SupervisorJournalRecord) or tail.execution_id != execution_id:
        raise SupervisorReconciliationError("Discovered journal tail has an invalid execution identity.")
    if tail.state != "terminal":
        raise SupervisorReconciliationError("Supervisor journal has not reached terminal state.")

    if spool_store is not None:
        if not isinstance(manifest, SupervisorManifest):
            raise TypeError("manifest must be an authenticated SupervisorManifest when spool_store is supplied")
        if (
            manifest.execution_id != execution_id
            or manifest.task_id != task_id
            or manifest.attempt_id != attempt_id
            or manifest.state != "starting"
            or manifest.capture_sequence != 0
        ):
            raise SupervisorReconciliationError(
                "Authenticated initial manifest does not match the execution, task, attempt, or initial checkpoint."
            )
        if not callable(getattr(spool_store, "open_completed", None)):
            raise TypeError("spool_store must provide open_completed()")
        capture = spool_store.open_completed(manifest)
    else:
        if spool_stream is None:
            raise ValueError("spool_stream or spool_store with an authenticated manifest is required")
        capture = RedactedOutputSpool.open_completed(
            spool_stream, max_output_bytes=max_output_bytes,
        )
    journal_sha256 = journal_store.record_digest(
        execution_id, sequence=tail.sequence, capability=capability,
    )
    callback = build_supervisor_terminal_ack_callback(
        reconciliation_store,
        verified_journal_record=tail,
        journal_sha256=journal_sha256,
        task_id=task_id,
        attempt_id=attempt_id,
        capture=capture,
    )
    if callback() is not True:
        raise SupervisorReconciliationError("PostgreSQL did not confirm durable supervisor acknowledgement.")
    return RecoveredSupervisorAcknowledgement(
        execution_id=execution_id,
        journal_sequence=tail.sequence,
        journal_sha256=journal_sha256,
        capture_sequence=capture.capture_sequence,
        capture=capture,
        acknowledged=True,
    )


def reconcile_completed_supervisor_from_root(
    *,
    journal_store: Any,
    manifest_store: Any,
    spool_store: Any,
    reconciliation_store: PostgresSupervisorReconciliationStore,
    execution_id: str,
    capability: bytes,
    task_id: str,
    attempt_id: str,
) -> RecoveredSupervisorAcknowledgement:
    """Load an authenticated manifest and recover/acknowledge from trusted root stores."""
    if not callable(getattr(manifest_store, "load", None)):
        raise TypeError("manifest_store must provide load()")
    manifest = manifest_store.load(execution_id, capability=capability)
    if not isinstance(manifest, SupervisorManifest):
        raise SupervisorReconciliationError("Manifest store returned an invalid manifest.")
    return reconcile_completed_supervisor_execution(
        journal_store=journal_store,
        reconciliation_store=reconciliation_store,
        execution_id=execution_id,
        capability=capability,
        task_id=task_id,
        attempt_id=attempt_id,
        spool_store=spool_store,
        manifest=manifest,
    )
