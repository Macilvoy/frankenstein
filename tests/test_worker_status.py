from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from integrations.worker_status import WorkerStatusError, WorkerStatusStore


def test_status_store_publishes_and_reads_health_snapshot(tmp_path):
    store = WorkerStatusStore("worker-a", tmp_path)
    store.acquire()
    try:
        store.publish(
            {"state": "running", "ready": True, "active_execution_count": 2},
            health={"worker": {"healthy": True}},
        )
        record = WorkerStatusStore.read("worker-a", tmp_path)
        assert record["worker_id"] == "worker-a"
        assert record["pid"] == os.getpid()
        assert record["service"]["active_execution_count"] == 2
        assert record["health"] == {"worker": {"healthy": True}}
        assert record["heartbeat_stale"] is False
        assert record["process_alive"] is True
    finally:
        store.close({"state": "stopped", "ready": False, "can_exit": True})

    record = WorkerStatusStore.read("worker-a", tmp_path)
    assert record["service"]["state"] == "stopped"


def test_status_store_rejects_duplicate_worker_identity(tmp_path):
    first = WorkerStatusStore("worker-a", tmp_path)
    second = WorkerStatusStore("worker-a", tmp_path)
    first.acquire()
    try:
        with pytest.raises(WorkerStatusError, match="already owns"):
            second.acquire()
    finally:
        first.close()


def test_status_store_detects_stale_heartbeat(tmp_path):
    store = WorkerStatusStore("worker-a", tmp_path)
    store.acquire()
    try:
        store.publish({"state": "running"})
        document = json.loads(store.path.read_text(encoding="utf-8"))
        document["updated_at"] = (
            datetime.now(timezone.utc) - timedelta(seconds=30)
        ).isoformat()
        store.path.write_text(json.dumps(document), encoding="utf-8")
        record = WorkerStatusStore.read("worker-a", tmp_path)
        assert record["heartbeat_stale"] is True
    finally:
        store.close()


def test_status_store_rejects_corrupt_record(tmp_path):
    store = WorkerStatusStore("worker-a", tmp_path)
    store.directory.mkdir(exist_ok=True)
    store.path.write_text("{broken", encoding="utf-8")
    with pytest.raises(WorkerStatusError, match="unreadable"):
        WorkerStatusStore.read("worker-a", tmp_path)


def test_status_store_rejects_symlink_record(tmp_path):
    store = WorkerStatusStore("worker-a", tmp_path)
    store.directory.mkdir(exist_ok=True)
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    try:
        store.path.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are unavailable in this environment.")
    with pytest.raises(WorkerStatusError, match="symlinks"):
        WorkerStatusStore.read("worker-a", tmp_path)
