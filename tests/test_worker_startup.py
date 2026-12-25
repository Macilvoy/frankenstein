from __future__ import annotations

import pytest

from integrations.worker_startup import wait_for_worker_ready


def test_wait_for_worker_ready_requires_fresh_live_ready_snapshot():
    records = iter([
        {
            "service": {"state": "starting", "ready": False},
            "process_alive": True, "heartbeat_stale": False,
        },
        {
            "service": {"state": "running", "ready": True},
            "process_alive": True, "heartbeat_stale": False,
        },
    ])
    clock = iter([10.0, 10.0, 10.25, 10.25])
    sleeps = []
    result = wait_for_worker_ready(
        "worker-a", timeout_seconds=2, poll_interval_seconds=0.25,
        read_status=lambda worker_id: next(records),
        sleep=sleeps.append, monotonic=lambda: next(clock),
    )
    assert result.status == "ready"
    assert result.last_state == "running"
    assert result.elapsed_seconds == 0.25
    assert sleeps == [0.25]


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (None, "timed_out"),
        ({"service": None, "process_alive": True}, "invalid_status"),
        (
            {"service": {"state": "failed", "ready": False},
             "process_alive": True, "heartbeat_stale": False},
            "failed",
        ),
        (
            {"service": {"state": "starting", "ready": False},
             "process_alive": True, "heartbeat_stale": True},
            "stale",
        ),
        (
            {"service": {"state": "starting", "ready": False},
             "process_alive": False, "heartbeat_stale": False},
            "timed_out",
        ),
        (
            {"service": {"state": "stopped", "ready": False},
             "process_alive": False, "heartbeat_stale": False},
            "process_exited",
        ),
    ],
)
def test_wait_for_worker_ready_does_not_misreport_startup(record, expected):
    now = [0.0]
    def sleep(seconds):
        now[0] += seconds
    result = wait_for_worker_ready(
        "worker-a", timeout_seconds=0.5, poll_interval_seconds=0.5,
        read_status=lambda worker_id: record, sleep=sleep,
        monotonic=lambda: now[0],
    )
    assert result.status == expected


def test_wait_for_worker_ready_allows_new_instance_to_replace_old_dead_snapshot():
    records = iter([
        {
            "service": {"state": "running", "ready": True},
            "process_alive": False, "heartbeat_stale": True,
        },
        {
            "service": {"state": "starting", "ready": False},
            "process_alive": True, "heartbeat_stale": False,
        },
        {
            "service": {"state": "running", "ready": True},
            "process_alive": True, "heartbeat_stale": False,
        },
    ])
    now = [0.0]
    def sleep(seconds):
        now[0] += seconds
    result = wait_for_worker_ready(
        "worker-a", timeout_seconds=2, poll_interval_seconds=0.25,
        read_status=lambda worker_id: next(records), sleep=sleep,
        monotonic=lambda: now[0],
    )
    assert result.status == "ready"
    assert result.last_state == "running"
    assert now[0] == 0.5


def test_wait_for_worker_ready_ignores_previous_failed_instance_until_replaced():
    records = iter([
        {
            "pid": 100, "started_at": "old-start",
            "service": {"state": "failed", "ready": False},
            "process_alive": False, "heartbeat_stale": True,
        },
        {
            "pid": 200, "started_at": "new-start",
            "service": {"state": "starting", "ready": False},
            "process_alive": True, "heartbeat_stale": False,
        },
        {
            "pid": 200, "started_at": "new-start",
            "service": {"state": "running", "ready": True},
            "process_alive": True, "heartbeat_stale": False,
        },
    ])
    now = [0.0]
    def sleep(seconds):
        now[0] += seconds
    result = wait_for_worker_ready(
        "worker-a", timeout_seconds=2, poll_interval_seconds=0.25,
        read_status=lambda worker_id: next(records), sleep=sleep,
        monotonic=lambda: now[0], previous_pid=100,
        previous_started_at="old-start",
    )
    assert result.status == "ready"
    assert result.last_state == "running"
    assert now[0] == 0.5


def test_wait_for_worker_ready_fails_closed_on_unreadable_status():
    from integrations.worker_status import WorkerStatusError
    def reader(worker_id):
        raise WorkerStatusError("private filesystem detail")
    result = wait_for_worker_ready(
        "worker-a", read_status=reader, monotonic=lambda: 2.0,
    )
    assert result.status == "invalid_status"


def test_wait_for_worker_ready_times_out_without_intervention():
    now = [0.0]
    record = {
        "service": {"state": "starting", "ready": False},
        "process_alive": True, "heartbeat_stale": False,
    }
    def sleep(seconds):
        now[0] += seconds
    result = wait_for_worker_ready(
        "worker-a", timeout_seconds=1, poll_interval_seconds=0.4,
        read_status=lambda worker_id: record, sleep=sleep,
        monotonic=lambda: now[0],
    )
    assert result.status == "timed_out"
    assert result.last_state == "starting"
    assert now[0] == 1.0


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"timeout_seconds": 0}, "timeout_seconds"),
        ({"timeout_seconds": float("nan")}, "timeout_seconds"),
        ({"poll_interval_seconds": -1}, "poll_interval_seconds"),
    ],
)
def test_wait_for_worker_ready_rejects_invalid_timing(kwargs, message):
    with pytest.raises(ValueError, match=message):
        wait_for_worker_ready("worker-a", **kwargs)
