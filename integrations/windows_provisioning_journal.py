"""Durable intent journal for future Windows service provisioning.

This module records transaction intent and verified outcomes. It never performs
filesystem, ACL, credential, or SCM mutations. Recovery is deliberately a plan:
callers must reconcile the live resource state before any compensating action.
The containing directory must be provisioned and ACL-protected by a future
trusted installer before this journal is used for privileged operations.
"""
from __future__ import annotations

import hashlib
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Mapping


class WindowsProvisioningJournalError(RuntimeError):
    """The provisioning journal is unsafe, corrupt, or unavailable."""


@dataclass(frozen=True, slots=True)
class ProvisioningRecoveryAction:
    resource_id: str
    action: str
    previous_value: str
    desired_value: str


class WindowsProvisioningJournal:
    """Append-only, hash-chained transaction log with conservative recovery plans."""

    def __init__(self, directory: str | Path, transaction_id: str, *, store_lease=None) -> None:
        if not isinstance(transaction_id, str) or not transaction_id.strip():
            raise WindowsProvisioningJournalError("A transaction ID is required.")
        self.directory = Path(directory)
        self.path = self.directory / "provisioning.jsonl"
        self.lock_path = self.directory / "provisioning.lock"
        self.transaction_id = transaction_id
        self.store_lease = store_lease
        self._owns_store_lease = False
        self._closed = False

    @classmethod
    def open_verified_store(
        cls, directory: str | Path, transaction_id: str, *, guard, policy
    ) -> "WindowsProvisioningJournal":
        """Open a journal session that owns a lease returned by the store guard.

        The policy path, requested directory, and attested path must identify
        the same location. The lease is closed if journal construction fails
        and remains owned by the returned journal until close/context exit.
        """
        requested = os.path.normcase(os.path.abspath(os.fspath(directory)))
        policy_path = os.path.normcase(os.path.abspath(os.fspath(policy.path)))
        if requested != policy_path:
            raise WindowsProvisioningJournalError(
                "Journal directory must match the reviewed provisioning-store policy."
            )
        lease = guard.open_verified(policy)
        try:
            attested = os.path.normcase(
                os.path.abspath(os.fspath(lease.attestation.path))
            )
            if attested != requested:
                raise WindowsProvisioningJournalError(
                    "Verified provisioning-store lease attests a different directory."
                )
            journal = cls(directory, transaction_id, store_lease=lease)
            journal._owns_store_lease = True
            return journal
        except Exception:
            lease.close()
            raise

    def close(self) -> None:
        """Close a lease acquired by open_verified_store; safe to call repeatedly."""
        if self._closed:
            return
        self._closed = True
        if self._owns_store_lease and self.store_lease is not None:
            self.store_lease.close()

    def __enter__(self) -> "WindowsProvisioningJournal":
        if self._closed:
            raise WindowsProvisioningJournalError("Journal session is closed.")
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.close()

    @contextmanager
    def _locked(self) -> Iterator[None]:
        if self._closed:
            raise WindowsProvisioningJournalError("Journal session is closed.")
        try:
            if os.name == "nt":
                if self.store_lease is None:
                    raise WindowsProvisioningJournalError(
                        "Windows journal I/O requires a verified provisioning-store lease."
                    )
                self._ensure_windows_store_files()
                import msvcrt
                lock_fd = self.store_lease.open_file_descriptor(
                    "provisioning.lock", os.O_RDWR
                )
                try:
                    if os.fstat(lock_fd).st_size == 0:
                        os.write(lock_fd, b"\0")
                        os.fsync(lock_fd)
                    os.lseek(lock_fd, 0, os.SEEK_SET)
                    msvcrt.locking(lock_fd, msvcrt.LK_LOCK, 1)
                    try:
                        yield
                    finally:
                        os.lseek(lock_fd, 0, os.SEEK_SET)
                        msvcrt.locking(lock_fd, msvcrt.LK_UNLCK, 1)
                finally:
                    os.close(lock_fd)
                return
            if not self.directory.is_dir() or self.directory.is_symlink():
                raise WindowsProvisioningJournalError(
                    "Journal directory must already exist and cannot be a symlink."
                )
            if self.path.is_symlink() or self.lock_path.is_symlink():
                raise WindowsProvisioningJournalError("Journal files cannot be symlinks.")
            with self.lock_path.open("a+b") as lock:
                import fcntl
                os.chmod(self.lock_path, 0o600)
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except WindowsProvisioningJournalError:
            raise
        except Exception:
            raise WindowsProvisioningJournalError("Journal lock is unavailable.") from None

    def _ensure_windows_store_files(self) -> None:
        opened = set(self.store_lease.file_handles)
        for name in ("provisioning.lock", "provisioning.jsonl"):
            if name not in opened:
                self.store_lease.open_file(name)

    @staticmethod
    def _canonical(record: dict) -> bytes:
        return json.dumps(
            record, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")

    @staticmethod
    def _decode(raw: bytes) -> list[dict]:
        if not raw:
            return []
        if not raw.endswith(b"\n"):
            raise WindowsProvisioningJournalError("Journal has an incomplete trailing record.")
        records = []
        previous_hash = None
        for index, line in enumerate(raw.splitlines(), 1):
            try:
                def reject_duplicates(pairs):
                    result = {}
                    for key, value in pairs:
                        if key in result:
                            raise ValueError("Duplicate key")
                        result[key] = value
                    return result
                item = json.loads(line.decode("utf-8"), object_pairs_hook=reject_duplicates)
                legacy_fields = {
                    "schema_version", "transaction_id", "sequence", "event",
                    "resource_id", "previous_value", "desired_value",
                    "observed_value", "previous_hash", "event_hash",
                }
                current_fields = legacy_fields | {"resource_definition"}
                if not isinstance(item, dict) or set(item) not in (legacy_fields, current_fields):
                    raise ValueError("Invalid fields")
                if item["schema_version"] != 1 or item["sequence"] != index:
                    raise ValueError("Invalid schema or sequence")
                if item["previous_hash"] != previous_hash:
                    raise ValueError("Broken chain")
                digest_input = dict(item)
                digest_input.pop("event_hash")
                expected = hashlib.sha256(WindowsProvisioningJournal._canonical(digest_input)).hexdigest()
                if item["event_hash"] != expected:
                    raise ValueError("Invalid digest")
                item.setdefault("resource_definition", None)
                if not isinstance(item["transaction_id"], str) or not item["transaction_id"]:
                    raise ValueError("Invalid transaction")
                if item["event"] not in {
                    "started", "resource_intent", "resource_applied",
                    "resource_verified", "resource_restored", "committed", "rolled_back",
                }:
                    raise ValueError("Invalid event")
                for field in ("resource_id", "previous_value", "desired_value", "observed_value", "resource_definition"):
                    if item[field] is not None and not isinstance(item[field], str):
                        raise ValueError("Invalid value type")
            except Exception:
                raise WindowsProvisioningJournalError(
                    f"Journal integrity validation failed at record {index}."
                ) from None
            records.append(item)
            previous_hash = item["event_hash"]
        return records

    def _read_unlocked(self) -> list[dict]:
        try:
            if os.name == "nt":
                if self.store_lease is None:
                    raise WindowsProvisioningJournalError(
                        "Windows journal reads require a verified provisioning-store lease."
                    )
                descriptor = self.store_lease.open_file_descriptor(
                    "provisioning.jsonl", os.O_RDONLY
                )
                try:
                    os.lseek(descriptor, 0, os.SEEK_SET)
                    chunks = []
                    while True:
                        chunk = os.read(descriptor, 1024 * 1024)
                        if not chunk:
                            break
                        chunks.append(chunk)
                    raw = b"".join(chunks)
                finally:
                    os.close(descriptor)
            else:
                if self.path.is_symlink():
                    raise WindowsProvisioningJournalError("Journal cannot be a symlink.")
                raw = self.path.read_bytes() if self.path.exists() else b""
        except WindowsProvisioningJournalError:
            raise
        except OSError:
            raise WindowsProvisioningJournalError("Journal cannot be read.") from None
        records = self._decode(raw)
        if any(item["transaction_id"] != self.transaction_id for item in records):
            raise WindowsProvisioningJournalError("Journal transaction ID mismatch.")
        self._validate_state(records)
        return records

    @staticmethod
    def _validate_state(records: list[dict]) -> None:
        if not records:
            return
        if records[0]["event"] != "started":
            raise WindowsProvisioningJournalError("Journal must begin with transaction start.")
        resources: dict[str, dict] = {}
        terminal = False
        for item in records[1:]:
            event, key = item["event"], item["resource_id"]
            if terminal:
                raise WindowsProvisioningJournalError("Journal contains events after termination.")
            if event == "resource_intent":
                if not isinstance(key, str) or not key or key in resources:
                    raise WindowsProvisioningJournalError("Invalid or duplicate resource intent.")
                if not isinstance(item["previous_value"], str) or not isinstance(item["desired_value"], str):
                    raise WindowsProvisioningJournalError("Resource intent requires before and desired values.")
                definition = item["resource_definition"]
                if definition is not None and (not isinstance(definition, str) or not Path(definition).is_absolute()):
                    raise WindowsProvisioningJournalError("Resource definition must be an absolute path.")
                resources[key] = {"definition": definition, "applied": False, "verified": False, "restored": False,
                                  "previous": item["previous_value"], "desired": item["desired_value"]}
            elif event in {"resource_applied", "resource_verified", "resource_restored"}:
                if key not in resources:
                    raise WindowsProvisioningJournalError("Resource event has no prior intent.")
                state = resources[key]
                if event == "resource_applied":
                    if state["applied"] or state["restored"]:
                        raise WindowsProvisioningJournalError("Invalid resource apply transition.")
                    state["applied"] = True
                elif event == "resource_verified":
                    if not state["applied"] or state["verified"] or state["restored"]:
                        raise WindowsProvisioningJournalError("Invalid resource verification transition.")
                    if item["observed_value"] != state["desired"]:
                        raise WindowsProvisioningJournalError("Verified value differs from desired value.")
                    state["verified"] = True
                else:
                    if state["restored"]:
                        raise WindowsProvisioningJournalError("Invalid resource restore transition.")
                    if item["observed_value"] != state["previous"]:
                        raise WindowsProvisioningJournalError("Restored value differs from previous value.")
                    state["restored"] = True
            elif event == "committed":
                if not resources or any(not state["verified"] or state["restored"] for state in resources.values()):
                    raise WindowsProvisioningJournalError("Cannot commit unverified resources.")
                terminal = True
            elif event == "rolled_back":
                if any(not state["restored"] for state in resources.values()):
                    raise WindowsProvisioningJournalError("Cannot close rollback with unrestored resources.")
                terminal = True
            else:
                raise WindowsProvisioningJournalError("Unexpected transaction event.")

    def _append_unlocked(self, event: str, *, resource_id=None, previous_value=None,
                         desired_value=None, observed_value=None, resource_definition=None) -> dict:
        records = self._read_unlocked()
        if not records and event != "started":
            raise WindowsProvisioningJournalError("Transaction must be started first.")
        if records and event == "started":
            raise WindowsProvisioningJournalError("Transaction is already started.")
        if not records and event == "started":
            pass
        elif records and records[-1]["event"] in {"committed", "rolled_back"}:
            raise WindowsProvisioningJournalError("Transaction is already terminal.")
        record = {
            "schema_version": 1, "transaction_id": self.transaction_id,
            "sequence": len(records) + 1, "event": event,
            "resource_id": resource_id, "previous_value": previous_value,
            "desired_value": desired_value, "observed_value": observed_value,
            "resource_definition": resource_definition,
            "previous_hash": records[-1]["event_hash"] if records else None,
        }
        record["event_hash"] = hashlib.sha256(self._canonical(record)).hexdigest()
        candidate = records + [record]
        self._validate_state(candidate)
        encoded = self._canonical(record) + b"\n"
        try:
            if os.name == "nt":
                if self.store_lease is None:
                    raise WindowsProvisioningJournalError(
                        "Windows journal appends require a verified provisioning-store lease."
                    )
                descriptor = self.store_lease.open_file_descriptor(
                    "provisioning.jsonl", os.O_WRONLY | os.O_APPEND
                )
                try:
                    offset = 0
                    while offset < len(encoded):
                        written = os.write(descriptor, encoded[offset:])
                        if written <= 0:
                            raise OSError("Short journal write.")
                        offset += written
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
            else:
                flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
                if hasattr(os, "O_NOFOLLOW"):
                    flags |= os.O_NOFOLLOW
                descriptor = os.open(self.path, flags, 0o600)
                with os.fdopen(descriptor, "ab") as stream:
                    if stream.write(encoded) != len(encoded):
                        raise OSError("Short journal write.")
                    stream.flush()
                    os.fsync(stream.fileno())
                directory_fd = os.open(self.directory, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
        except WindowsProvisioningJournalError:
            raise
        except Exception:
            raise WindowsProvisioningJournalError("Journal event was not durably appended.") from None
        return record

    def append(self, event: str, **values) -> dict:
        if event not in {"started", "resource_intent", "resource_applied",
                         "resource_verified", "resource_restored", "committed", "rolled_back"}:
            raise WindowsProvisioningJournalError("Unsupported journal event.")
        with self._locked():
            return self._append_unlocked(event, **values)

    def read(self) -> tuple[dict, ...]:
        with self._locked():
            return tuple(self._read_unlocked())

    def resource_definitions(self) -> dict[str, str]:
        """Return absolute resource paths explicitly recorded in validated intents."""
        with self._locked():
            records = self._read_unlocked()
        return {
            item["resource_id"]: item["resource_definition"]
            for item in records
            if item["event"] == "resource_intent" and item["resource_definition"] is not None
        }

    @staticmethod
    def _recovery_actions_from_records(
        records: list[dict], observed_values: Mapping[str, str]
    ) -> tuple[ProvisioningRecoveryAction, ...]:
        if not records or records[-1]["event"] in {"committed", "rolled_back"}:
            return ()
        state: dict[str, dict] = {}
        for item in records[1:]:
            if item["event"] == "resource_intent":
                state[item["resource_id"]] = {
                    "previous": item["previous_value"], "desired": item["desired_value"],
                    "applied": False, "verified": False, "restored": False,
                }
            elif item["event"] == "resource_applied":
                state[item["resource_id"]]["applied"] = True
            elif item["event"] == "resource_verified":
                state[item["resource_id"]]["verified"] = True
            elif item["event"] == "resource_restored":
                state[item["resource_id"]]["restored"] = True
        actions = []
        for key, item in state.items():
            if item["restored"]:
                continue
            if not item["applied"]:
                action = "intent_without_apply_record_manual_reconciliation"
            elif key not in observed_values:
                action = "manual_reconciliation_required"
            elif observed_values[key] == item["previous"]:
                action = "already_at_previous_value"
            elif observed_values[key] == item["desired"]:
                action = "restore_previous_value"
            else:
                action = "unexpected_state_manual_reconciliation"
            actions.append(ProvisioningRecoveryAction(
                key, action, item["previous"], item["desired"]
            ))
        return tuple(actions)

    def recovery_snapshot(
        self, observed_values: Mapping[str, str]
    ) -> tuple[tuple[dict, ...], tuple[ProvisioningRecoveryAction, ...]]:
        """Read validated events and derive recovery actions under one journal lock."""
        if not isinstance(observed_values, Mapping) or any(
            not isinstance(key, str) or not isinstance(value, str)
            for key, value in observed_values.items()
        ):
            raise WindowsProvisioningJournalError(
                "Observed resource values must map string IDs to strings."
            )
        with self._locked():
            records = tuple(self._read_unlocked())
            actions = self._recovery_actions_from_records(
                list(records), observed_values
            )
        return records, actions

    def recovery_plan(
        self, observed_values: Mapping[str, str]
    ) -> tuple[ProvisioningRecoveryAction, ...]:
        """Return compare-before-restore actions; never mutates resources."""
        _records, actions = self.recovery_snapshot(observed_values)
        return actions
