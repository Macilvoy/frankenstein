"""Durable, idempotent storage for redacted detached-supervisor output batches."""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from core.orchestrator.database import DatabaseRuntime


class SupervisorOutputStoreError(RuntimeError):
    """A durable output batch conflicts with the execution's stored stream."""


@dataclass(frozen=True, slots=True)
class PersistedSupervisorOutput:
    execution_id: str
    through_sequence: int
    payload: bytes


class PostgresSupervisorOutputStore:
    """Persist redacted batches and recover the last durable capture sequence.

    The callable interface matches DetachedSupervisorAdapterBridge's persistence
    callback. Replaying an already committed sequence is safe only when the
    payload digest matches exactly. The cursor is derived from committed rows,
    so a worker crash cannot persist a cursor ahead of its output bytes.
    """

    def __init__(
        self,
        database: DatabaseRuntime,
        execution_id: str,
        *,
        max_total_bytes: int = 64 * 1024 * 1024,
    ) -> None:
        if not isinstance(database, DatabaseRuntime):
            raise TypeError("database must be a DatabaseRuntime")
        if not isinstance(execution_id, str) or not execution_id or len(execution_id) > 128:
            raise ValueError("execution_id must contain 1 to 128 characters")
        if type(max_total_bytes) is not int or not 1 <= max_total_bytes <= 1024 * 1024 * 1024:
            raise ValueError("max_total_bytes is outside the permitted bound")
        schema = database.settings.schema
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid PostgreSQL schema identifier")
        self._database = database
        self.execution_id = execution_id
        self._table = '"' + schema + '".frank_supervisor_output_batches'
        self._max_total_bytes = max_total_bytes

    def __call__(self, payload: bytes, through_sequence: int) -> bool:
        if not isinstance(payload, bytes) or not payload or len(payload) > 65536:
            raise ValueError("output payload must contain 1 to 65536 bytes")
        if type(through_sequence) is not int or through_sequence <= 0:
            raise ValueError("through_sequence must be a positive integer")
        digest = hashlib.sha256(payload).hexdigest()
        with self._database.connect(purpose="supervisor.output_persist") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtext(%s))",
                    (self.execution_id,),
                )
                cursor.execute(
                    f"""SELECT payload_sha256, payload
                        FROM {self._table}
                        WHERE execution_id=%s AND through_sequence=%s
                        FOR UPDATE""",
                    (self.execution_id, through_sequence),
                )
                existing = cursor.fetchone()
                if existing is not None:
                    if existing[0].strip() != digest or bytes(existing[1]) != payload:
                        raise SupervisorOutputStoreError(
                            "A replayed output sequence contains different bytes."
                        )
                    return True

                cursor.execute(
                    f"""SELECT COALESCE(MAX(through_sequence), 0),
                               COALESCE(SUM(octet_length(payload)), 0)
                        FROM {self._table} WHERE execution_id=%s""",
                    (self.execution_id,),
                )
                last_sequence, total_bytes = cursor.fetchone()
                if through_sequence <= int(last_sequence):
                    raise SupervisorOutputStoreError(
                        "Output sequence is older than the durable cursor."
                    )
                if int(total_bytes) + len(payload) > self._max_total_bytes:
                    raise SupervisorOutputStoreError("Durable output quota exceeded.")
                cursor.execute(
                    f"""INSERT INTO {self._table}
                        (execution_id, through_sequence, payload, payload_sha256)
                        VALUES (%s, %s, %s, %s)""",
                    (self.execution_id, through_sequence, payload, digest),
                )
        return True

    def load(self) -> tuple[PersistedSupervisorOutput, ...]:
        with self._database.connect(purpose="supervisor.output_recover") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""SELECT through_sequence, payload, payload_sha256
                        FROM {self._table} WHERE execution_id=%s
                        ORDER BY through_sequence""",
                    (self.execution_id,),
                )
                rows = cursor.fetchall()
        result = []
        previous = 0
        total = 0
        for sequence, raw_payload, digest in rows:
            payload = bytes(raw_payload)
            if type(sequence) is not int or sequence <= previous:
                raise SupervisorOutputStoreError("Durable output sequence is invalid.")
            if not payload or len(payload) > 65536 or hashlib.sha256(payload).hexdigest() != digest.strip():
                raise SupervisorOutputStoreError("Durable output payload integrity check failed.")
            total += len(payload)
            if total > self._max_total_bytes:
                raise SupervisorOutputStoreError("Durable output quota exceeded.")
            result.append(PersistedSupervisorOutput(self.execution_id, sequence, payload))
            previous = sequence
        return tuple(result)

    @property
    def next_sequence(self) -> int:
        batches = self.load()
        return batches[-1].through_sequence if batches else 0

    def output_bytes(self) -> bytes:
        return b"".join(batch.payload for batch in self.load())
