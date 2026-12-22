"""Durable, exclusive native harness session affinity.

Affinity is opt-in: callers must provide a stable affinity key. The key is
hashed together with project/checkout and execution identity so sessions
cannot cross those boundaries. An interrupted reservation is never reclaimed
automatically; it must be reconciled explicitly before reuse.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID


class NativeSessionAffinityError(RuntimeError):
    """Base error for durable native-session affinity."""


class NativeSessionAffinityConflict(NativeSessionAffinityError):
    """The affinity is owned, uncertain, or inconsistent."""


@dataclass(frozen=True)
class NativeSessionAffinity:
    scope_hash: str
    native_session_id: str | None
    state: str
    owner_worker_id: str | None
    owner_task_id: str | None
    owner_attempt_id: str | None
    updated_at: datetime


def _required_text(value: Any, name: str, maximum: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise ValueError(f"{name} must be a non-empty string of at most {maximum} characters.")
    return value.strip()


def _optional_uuid(value: Any, name: str) -> str | None:
    if value is None:
        return None
    try:
        return str(UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError(f"{name} must be a UUID or None.") from exc


def _optional_identifier(value: Any, name: str, maximum: int) -> str | None:
    if value is None:
        return None
    return _required_text(value, name, maximum)


def native_session_scope_hash(
    *,
    affinity_key: str,
    project_id: str | None,
    checkout_id: str | None,
    harness_id: str,
    model_id: str,
    role_id: str,
) -> str:
    """Return a stable digest over the complete session-isolation boundary."""
    key = _required_text(affinity_key, "affinity_key", 256)
    payload = {
        "affinity_key": key,
        "project_id": _optional_identifier(project_id, "project_id", 255),
        "checkout_id": _optional_uuid(checkout_id, "checkout_id"),
        "harness_id": _required_text(harness_id, "harness_id", 128),
        "model_id": _required_text(model_id, "model_id", 255),
        "role_id": _required_text(role_id, "role_id", 128),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class NativeSessionAffinityRepository:
    """PostgreSQL store for exclusive, project-scoped native session reuse."""

    def __init__(self, database: Any) -> None:
        self.database = database
        schema = database.settings.schema
        if not isinstance(schema, str) or not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid PostgreSQL schema identifier.")
        self._table = '"' + schema + '".frank_native_session_affinities'

    @staticmethod
    def _scope(
        *, affinity_key: str, project_id: str | None, checkout_id: str | None,
        harness_id: str, model_id: str, role_id: str,
    ) -> tuple[str, str | None, str | None, str, str, str]:
        return (
            native_session_scope_hash(
                affinity_key=affinity_key, project_id=project_id,
                checkout_id=checkout_id, harness_id=harness_id,
                model_id=model_id, role_id=role_id,
            ),
            _optional_identifier(project_id, "project_id", 255),
            _optional_uuid(checkout_id, "checkout_id"),
            _required_text(harness_id, "harness_id", 128),
            _required_text(model_id, "model_id", 255),
            _required_text(role_id, "role_id", 128),
        )

    def reserve(
        self, *, affinity_key: str, project_id: str | None,
        checkout_id: str | None, harness_id: str, model_id: str,
        role_id: str, worker_id: str, task_id: str, attempt_id: str,
    ) -> str | None:
        """Exclusively reserve an affinity and return its resumable session ID.

        Returns None for a new affinity. Repeating the same reservation for
        the same worker/task/attempt is idempotent. Other owners and uncertain
        reservations fail closed.
        """
        scope = self._scope(
            affinity_key=affinity_key, project_id=project_id,
            checkout_id=checkout_id, harness_id=harness_id,
            model_id=model_id, role_id=role_id,
        )
        worker = _required_text(worker_id, "worker_id", 255)
        task = str(UUID(str(task_id)))
        attempt = str(UUID(str(attempt_id)))
        with self.database.connect(purpose="native_session_affinity.reserve") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    INSERT INTO {self._table} (
                        scope_hash, project_id, checkout_id, harness_id,
                        model_id, role_id, state
                    ) VALUES (%s, %s, %s, %s, %s, %s, 'available')
                    ON CONFLICT (scope_hash) DO NOTHING
                    """,
                    scope,
                )
                cursor.execute(
                    f"""
                    SELECT native_session_id, state, owner_worker_id,
                           owner_task_id, owner_attempt_id
                    FROM {self._table}
                    WHERE scope_hash = %s
                    FOR UPDATE
                    """,
                    (scope[0],),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NativeSessionAffinityError("Affinity row disappeared during reservation.")
                session_id, state, owner_worker, owner_task, owner_attempt = row
                same_owner = (
                    owner_worker == worker and str(owner_task) == task
                    and str(owner_attempt) == attempt
                )
                if state == "uncertain":
                    raise NativeSessionAffinityConflict(
                        "Native session affinity is uncertain and requires explicit reconciliation."
                    )
                if state == "reserved" and not same_owner:
                    raise NativeSessionAffinityConflict(
                        "Native session affinity is already reserved by another execution."
                    )
                if state == "reserved":
                    return session_id
                cursor.execute(
                    f"""
                    UPDATE {self._table}
                    SET state = 'reserved', owner_worker_id = %s,
                        owner_task_id = %s, owner_attempt_id = %s,
                        reserved_at = NOW(), updated_at = NOW()
                    WHERE scope_hash = %s AND state = 'available'
                    """,
                    (worker, task, attempt, scope[0]),
                )
                if cursor.rowcount != 1:
                    raise NativeSessionAffinityConflict("Native session reservation changed concurrently.")
                return session_id

    def record_session(
        self, *, affinity_key: str, project_id: str | None,
        checkout_id: str | None, harness_id: str, model_id: str,
        role_id: str, worker_id: str, task_id: str, attempt_id: str,
        native_session_id: str,
    ) -> None:
        """Persist the native session ID for the current reservation owner."""
        scope = self._scope(
            affinity_key=affinity_key, project_id=project_id,
            checkout_id=checkout_id, harness_id=harness_id,
            model_id=model_id, role_id=role_id,
        )
        session = _required_text(native_session_id, "native_session_id", 512)
        worker = _required_text(worker_id, "worker_id", 255)
        task, attempt = str(UUID(str(task_id))), str(UUID(str(attempt_id)))
        with self.database.connect(purpose="native_session_affinity.record") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT native_session_id FROM {self._table} "
                    "WHERE scope_hash = %s AND state = 'reserved' "
                    "AND owner_worker_id = %s AND owner_task_id = %s "
                    "AND owner_attempt_id = %s FOR UPDATE",
                    (scope[0], worker, task, attempt),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NativeSessionAffinityConflict(
                        "Only the current reservation owner may record a native session."
                    )
                if row[0] is not None and row[0] != session:
                    raise NativeSessionAffinityConflict(
                        "Native session ID conflicts with the persisted affinity."
                    )
                cursor.execute(
                    f"UPDATE {self._table} SET native_session_id = %s, updated_at = NOW() "
                    "WHERE scope_hash = %s",
                    (session, scope[0]),
                )

    def finish(
        self, *, affinity_key: str, project_id: str | None,
        checkout_id: str | None, harness_id: str, model_id: str,
        role_id: str, worker_id: str, task_id: str, attempt_id: str,
        terminal_confirmed: bool,
    ) -> None:
        """Release only a confirmed terminal session; otherwise quarantine it."""
        if not isinstance(terminal_confirmed, bool):
            raise TypeError("terminal_confirmed must be a boolean.")
        scope = self._scope(
            affinity_key=affinity_key, project_id=project_id,
            checkout_id=checkout_id, harness_id=harness_id,
            model_id=model_id, role_id=role_id,
        )
        worker = _required_text(worker_id, "worker_id", 255)
        task, attempt = str(UUID(str(task_id))), str(UUID(str(attempt_id)))
        with self.database.connect(purpose="native_session_affinity.finish") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT native_session_id FROM {self._table} "
                    "WHERE scope_hash = %s AND state = 'reserved' "
                    "AND owner_worker_id = %s AND owner_task_id = %s "
                    "AND owner_attempt_id = %s FOR UPDATE",
                    (scope[0], worker, task, attempt),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NativeSessionAffinityConflict(
                        "Only the current reservation owner may finish an affinity."
                    )
                reusable = terminal_confirmed and row[0] is not None
                if reusable:
                    cursor.execute(
                        f"UPDATE {self._table} SET state = 'available', "
                        "owner_worker_id = NULL, owner_task_id = NULL, "
                        "owner_attempt_id = NULL, reserved_at = NULL, updated_at = NOW() "
                        "WHERE scope_hash = %s",
                        (scope[0],),
                    )
                else:
                    cursor.execute(
                        f"UPDATE {self._table} SET state = 'uncertain', updated_at = NOW() "
                        "WHERE scope_hash = %s",
                        (scope[0],),
                    )

    def record_session_for_scope(
        self, *, scope_hash: str, worker_id: str, task_id: str,
        attempt_id: str, native_session_id: str,
    ) -> None:
        """Record a session using the persisted, non-secret scope digest."""
        digest = _required_text(scope_hash, "scope_hash", 64)
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("scope_hash must be a SHA-256 hex digest.")
        session = _required_text(native_session_id, "native_session_id", 512)
        worker = _required_text(worker_id, "worker_id", 255)
        task, attempt = str(UUID(str(task_id))), str(UUID(str(attempt_id)))
        with self.database.connect(purpose="native_session_affinity.record") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT native_session_id FROM {self._table} "
                    "WHERE scope_hash = %s AND state = 'reserved' "
                    "AND owner_worker_id = %s AND owner_task_id = %s "
                    "AND owner_attempt_id = %s FOR UPDATE",
                    (digest, worker, task, attempt),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NativeSessionAffinityConflict(
                        "Only the current reservation owner may record a native session."
                    )
                if row[0] is not None and row[0] != session:
                    raise NativeSessionAffinityConflict(
                        "Native session ID conflicts with the persisted affinity."
                    )
                cursor.execute(
                    f"UPDATE {self._table} SET native_session_id = %s, updated_at = NOW() "
                    "WHERE scope_hash = %s",
                    (session, digest),
                )

    def finish_for_scope(
        self, *, scope_hash: str, worker_id: str, task_id: str,
        attempt_id: str, terminal_confirmed: bool,
    ) -> None:
        """Release a known terminal session or quarantine an uncertain one."""
        digest = _required_text(scope_hash, "scope_hash", 64)
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("scope_hash must be a SHA-256 hex digest.")
        if not isinstance(terminal_confirmed, bool):
            raise TypeError("terminal_confirmed must be a boolean.")
        worker = _required_text(worker_id, "worker_id", 255)
        task, attempt = str(UUID(str(task_id))), str(UUID(str(attempt_id)))
        with self.database.connect(purpose="native_session_affinity.finish") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT native_session_id FROM {self._table} "
                    "WHERE scope_hash = %s AND state = 'reserved' "
                    "AND owner_worker_id = %s AND owner_task_id = %s "
                    "AND owner_attempt_id = %s FOR UPDATE",
                    (digest, worker, task, attempt),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NativeSessionAffinityConflict(
                        "Only the current reservation owner may finish an affinity."
                    )
                if terminal_confirmed and row[0] is not None:
                    cursor.execute(
                        f"UPDATE {self._table} SET state = 'available', "
                        "owner_worker_id = NULL, owner_task_id = NULL, "
                        "owner_attempt_id = NULL, reserved_at = NULL, updated_at = NOW() "
                        "WHERE scope_hash = %s",
                        (digest,),
                    )
                else:
                    cursor.execute(
                        f"UPDATE {self._table} SET state = 'uncertain', updated_at = NOW() "
                        "WHERE scope_hash = %s",
                        (digest,),
                    )

    def reconcile_for_scope(
        self, *, scope_hash: str, expected_native_session_id: str | None,
        decision: str, reconciled_by: str, reason: str,
    ) -> None:
        """Explicitly resolve an uncertain affinity after operator verification.

        The reuse decision asserts that the native session was independently
        verified as resumable. Discard clears its ID and makes the scope
        available for a fresh native session. This never reclaims a live
        reservation and uses compare-and-set semantics on the observed ID.
        """
        digest = _required_text(scope_hash, "scope_hash", 64)
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("scope_hash must be a SHA-256 hex digest.")
        if decision not in {"reuse", "discard"}:
            raise ValueError("decision must be 'reuse' or 'discard'.")
        operator = _required_text(reconciled_by, "reconciled_by", 255)
        explanation = _required_text(reason, "reason", 2048)
        if expected_native_session_id is not None:
            expected_native_session_id = _required_text(
                expected_native_session_id, "expected_native_session_id", 512
            )
        if decision == "reuse" and expected_native_session_id is None:
            raise ValueError("A session ID is required when decision='reuse'.")
        replacement = (
            expected_native_session_id if decision == "reuse" else None
        )
        with self.database.connect(
            purpose="native_session_affinity.finish"
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT native_session_id FROM {self._table} "
                    "WHERE scope_hash = %s AND state = 'uncertain' FOR UPDATE",
                    (digest,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise NativeSessionAffinityConflict(
                        "Only an uncertain affinity can be explicitly reconciled."
                    )
                if row[0] != expected_native_session_id:
                    raise NativeSessionAffinityConflict(
                        "Native session identity changed; refresh before reconciling."
                    )
                cursor.execute(
                    f"UPDATE {self._table} SET native_session_id = %s, "
                    "state = 'available', owner_worker_id = NULL, "
                    "owner_task_id = NULL, owner_attempt_id = NULL, "
                    "reserved_at = NULL, updated_at = NOW(), "
                    "reconciled_at = NOW(), reconciled_by = %s, "
                    "reconciliation_reason = %s WHERE scope_hash = %s "
                    "AND state = 'uncertain'",
                    (replacement, operator, explanation, digest),
                )
                if cursor.rowcount != 1:
                    raise NativeSessionAffinityConflict(
                        "Affinity changed during explicit reconciliation."
                    )

    def get(
        self, *, affinity_key: str, project_id: str | None,
        checkout_id: str | None, harness_id: str, model_id: str,
        role_id: str,
    ) -> NativeSessionAffinity | None:
        scope = self._scope(
            affinity_key=affinity_key, project_id=project_id,
            checkout_id=checkout_id, harness_id=harness_id,
            model_id=model_id, role_id=role_id,
        )
        with self.database.connect(purpose="native_session_affinity.get") as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"SELECT scope_hash, native_session_id, state, owner_worker_id, "
                    "owner_task_id, owner_attempt_id, updated_at "
                    f"FROM {self._table} WHERE scope_hash = %s",
                    (scope[0],),
                )
                row = cursor.fetchone()
        if row is None:
            return None
        return NativeSessionAffinity(
            scope_hash=row[0], native_session_id=row[1], state=row[2],
            owner_worker_id=row[3],
            owner_task_id=str(row[4]) if row[4] else None,
            owner_attempt_id=str(row[5]) if row[5] else None,
            updated_at=row[6],
        )
