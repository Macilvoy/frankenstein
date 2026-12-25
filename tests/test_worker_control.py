from __future__ import annotations

import json

import pytest

from integrations.worker_control import WorkerControlError, WorkerControlStore


def test_control_store_publishes_and_consumes_graceful_stop(tmp_path):
    store = WorkerControlStore("worker-a", tmp_path)

    assert store.consume_stop_request() is False
    store.request_stop()
    assert store.path.is_file()
    assert store.consume_stop_request() is True
    assert store.consume_stop_request() is False


def test_control_store_clears_stale_request_before_worker_start(tmp_path):
    store = WorkerControlStore("worker-a", tmp_path)
    store.request_stop()

    store.clear()

    assert store.consume_stop_request() is False


def test_control_store_rejects_request_for_another_worker(tmp_path):
    store = WorkerControlStore("worker-a", tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text(json.dumps({
        "schema_version": 1,
        "worker_id": "worker-b",
        "command": "graceful_stop",
        "requested_at": "2026-12-20T00:00:00+00:00",
    }), encoding="utf-8")

    with pytest.raises(WorkerControlError, match="invalid"):
        store.consume_stop_request()


def test_control_store_rejects_corrupt_request(tmp_path):
    store = WorkerControlStore("worker-a", tmp_path)
    store.path.parent.mkdir(parents=True, exist_ok=True)
    store.path.write_text("{broken", encoding="utf-8")

    with pytest.raises(WorkerControlError, match="unreadable or invalid"):
        store.consume_stop_request()


def test_control_store_rejects_symlink_request(tmp_path):
    store = WorkerControlStore("worker-a", tmp_path)
    target = tmp_path / "target.json"
    target.write_text("{}", encoding="utf-8")
    try:
        store.path.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks are unavailable in this environment.")

    with pytest.raises(WorkerControlError, match="symlinks"):
        store.consume_stop_request()
