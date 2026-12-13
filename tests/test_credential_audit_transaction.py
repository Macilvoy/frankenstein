import json
import uuid
from datetime import datetime, timezone

import pytest

from core.credentials.archive_transaction import (
    CredentialAuditArchiveTransaction,
    CredentialAuditArchiveTransactionError,
)


def make_transaction(**overrides):
    values = {
        "transaction_id": str(uuid.uuid4()),
        "scope": "user-global",
        "owner_id": None,
        "created_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "stage": "prepared",
        "segment_filename": "segment-000001.jsonl",
        "segment_sha256": "a" * 64,
        "old_active_exists": True,
        "old_active_sha256": "b" * 64,
        "new_active_sha256": "c" * 64,
        "old_index_exists": False,
        "old_index_sha256": None,
        "new_index_sha256": "d" * 64,
        "staged_active_filename": "active.new",
        "staged_index_filename": "index.new",
        "backup_active_filename": "active.old",
        "backup_index_filename": "index.old",
    }
    values.update(overrides)
    return CredentialAuditArchiveTransaction.create(**values)


def test_transaction_round_trip():
    transaction = make_transaction()
    loaded = CredentialAuditArchiveTransaction.from_json(
        transaction.to_json().encode("utf-8")
    )
    assert loaded == transaction


def test_transaction_digest_detects_tampering():
    data = make_transaction().to_dict()
    data["stage"] = "committed"
    with pytest.raises(CredentialAuditArchiveTransactionError):
        CredentialAuditArchiveTransaction.from_dict(data)


def test_transaction_rejects_unknown_fields():
    data = make_transaction().to_dict()
    data["unexpected"] = True
    with pytest.raises(CredentialAuditArchiveTransactionError):
        CredentialAuditArchiveTransaction.from_dict(data)


def test_transaction_rejects_duplicate_json_keys():
    raw = make_transaction().to_json().replace(
        '"stage":"prepared"',
        '"stage":"prepared","stage":"committed"',
    ).encode("utf-8")
    with pytest.raises(CredentialAuditArchiveTransactionError):
        CredentialAuditArchiveTransaction.from_json(raw)


@pytest.mark.parametrize("stage", ["prepared", "index_replaced", "active_replaced", "committed"])
def test_transaction_accepts_supported_stages(stage):
    assert make_transaction(stage=stage).stage == stage


def test_transaction_rejects_unknown_stage():
    with pytest.raises(CredentialAuditArchiveTransactionError):
        make_transaction(stage="unknown")


def test_transaction_rejects_unsafe_filename():
    with pytest.raises(CredentialAuditArchiveTransactionError):
        make_transaction(segment_filename="../events.jsonl")


def test_transaction_rejects_missing_old_digest():
    with pytest.raises(CredentialAuditArchiveTransactionError):
        make_transaction(old_active_exists=True, old_active_sha256=None)


def test_transaction_allows_absent_old_files():
    transaction = make_transaction(
        old_active_exists=False,
        old_active_sha256=None,
        old_index_exists=False,
        old_index_sha256=None,
    )
    assert transaction.old_active_exists is False
    assert transaction.old_index_exists is False


def test_transaction_rejects_global_owner():
    with pytest.raises(CredentialAuditArchiveTransactionError):
        make_transaction(owner_id="unexpected")


def test_transaction_requires_project_owner():
    with pytest.raises(CredentialAuditArchiveTransactionError):
        make_transaction(scope="project", owner_id=None)
