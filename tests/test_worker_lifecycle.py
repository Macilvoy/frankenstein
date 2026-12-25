from __future__ import annotations

import pytest

from integrations.worker_lifecycle import wait_for_worker_stop


def test_wait_for_worker_stop_requires_clean_terminal_snapshot():
    records = iter([
        {
            "service": {"state": "running", "can_exit": False},
            "process_alive": True,
            "heartbeat_stale": False,
        },
        {
            "service": {"state": "stopped", "can_exit": True},
            "process_alive": False,
            "heartbeat_stale": False,
        },
    ])
    clock = iter([10.0, 10.0, 10.25, 10.25])
    sleeps = []

    result = wait_for_worker_stop(
        "worker-a",
        timeout_seconds=2,
        poll_interval_seconds=0.25,
        read_status=lambda worker_id: next(records),
        sleep=sleeps.append,
        monotonic=lambda: next(clock),
    )

    assert result.status == "stopped"
    assert result.last_state == "stopped"
    assert result.elapsed_seconds == 0.25
    assert sleeps == [0.25]


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (None, "missing_status"),
        ({"service": None, "process_alive": True}, "invalid_status"),
        (
            {
                "service": {"state": "failed"},
                "process_alive": False,
                "heartbeat_stale": False,
            },
            "failed",
        ),
        (
            {
                "service": {"state": "running", "can_exit": False},
                "process_alive": False,
                "heartbeat_stale": False,
            },
            "process_exited_uncleanly",
        ),
        (
            {
                "service": {"state": "running", "can_exit": False},
                "process_alive": True,
                "heartbeat_stale": True,
            },
            "stale",
        ),
    ],
)
def test_wait_for_worker_stop_does_not_misreport_uncertain_states(record, expected):
    result = wait_for_worker_stop(
        "worker-a",
        read_status=lambda worker_id: record,
        monotonic=lambda: 1.0,
    )
    assert result.status == expected


def test_wait_for_worker_stop_fails_closed_on_unreadable_status():
    from integrations.worker_status import WorkerStatusError

    def broken_reader(worker_id):
        raise WorkerStatusError("private filesystem detail")

    result = wait_for_worker_stop(
        "worker-a",
        read_status=broken_reader,
        monotonic=lambda: 4.0,
    )
    assert result.status == "invalid_status"
    assert result.last_state == "unknown"


def test_wait_for_worker_stop_times_out_without_terminating_process():
    now = [0.0]
    record = {
        "service": {"state": "draining", "can_exit": False},
        "process_alive": True,
        "heartbeat_stale": False,
    }

    def sleep(seconds):
        now[0] += seconds

    result = wait_for_worker_stop(
        "worker-a",
        timeout_seconds=1,
        poll_interval_seconds=0.4,
        read_status=lambda worker_id: record,
        sleep=sleep,
        monotonic=lambda: now[0],
    )

    assert result.status == "timed_out"
    assert result.last_state == "draining"
    assert now[0] == 1.0


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"timeout_seconds": 0}, "timeout_seconds"),
        ({"timeout_seconds": float("nan")}, "timeout_seconds"),
        ({"poll_interval_seconds": -1}, "poll_interval_seconds"),
    ],
)
def test_wait_for_worker_stop_rejects_invalid_timing(kwargs, message):
    with pytest.raises(ValueError, match=message):
        wait_for_worker_stop("worker-a", **kwargs)


def test_wait_for_worker_stop_waits_for_process_exit_after_stopped_snapshot():
    records = iter([
        {
            "service": {"state": "stopped", "can_exit": True},
            "process_alive": True,
            "heartbeat_stale": False,
        },
        {
            "service": {"state": "stopped", "can_exit": True},
            "process_alive": False,
            "heartbeat_stale": False,
        },
    ])
    now = [10.0]
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds

    result = wait_for_worker_stop(
        "worker-a", timeout_seconds=2, poll_interval_seconds=0.25,
        read_status=lambda worker_id: next(records),
        sleep=sleep, monotonic=lambda: now[0],
    )
    assert result.status == "stopped"
    assert result.elapsed_seconds == 0.25
    assert sleeps == [0.25]


def test_wait_for_worker_stop_times_out_when_stopped_process_remains_alive():
    now = [0.0]
    record = {
        "service": {"state": "stopped", "can_exit": True},
        "process_alive": True, "heartbeat_stale": False,
    }
    def sleep(seconds):
        now[0] += seconds
    result = wait_for_worker_stop(
        "worker-a", timeout_seconds=1, poll_interval_seconds=0.4,
        read_status=lambda worker_id: record,
        sleep=sleep, monotonic=lambda: now[0],
    )
    assert result.status == "timed_out"
    assert result.last_state == "stopped"
    assert now[0] == 1.0


def test_wait_for_worker_stop_does_not_accept_stopped_snapshot_with_stale_heartbeat():
    record = {
        "service": {"state": "stopped", "can_exit": True},
        "process_alive": True, "heartbeat_stale": True,
    }
    result = wait_for_worker_stop(
        "worker-a", read_status=lambda worker_id: record, monotonic=lambda: 1.0,
    )
    assert result.status == "stale"
