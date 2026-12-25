from __future__ import annotations

import pytest

from integrations.worker_diagnostics import (
    build_worker_diagnostic,
    render_worker_diagnostic,
)


def _record(**overrides):
    record = {
        "worker_id": "worker-a",
        "pid": 321,
        "heartbeat_age_seconds": 2.5,
        "heartbeat_stale": False,
        "process_alive": True,
        "service": {
            "state": "running",
            "ready": True,
            "active_execution_count": 1,
            "consecutive_failures": 0,
            "deferred_recoveries": 1,
            "recovery_deferred": False,
            "last_recovery_outcome": "no_recoverable_execution",
            "last_recovery_at": "2026-12-25T10:00:00+00:00",
            "last_recovery_error_type": "HarnessWorkerError",
            "last_recovery_error": "  execution requires manual reconciliation  ",
            "last_error": None,
            "can_exit": False,
        },
        "health": {
            "worker": {
                "health": "available",
                "active_sessions": [{
                    "task_id": "task-a",
                    "attempt_id": "attempt-a",
                    "execution_status": "running",
                    "classification": "healthy",
                    "age_seconds": 42,
                    "intervention": "none",
                }],
            },
        },
    }
    record.update(overrides)
    return record


def test_diagnostic_preserves_recovery_reason_after_empty_scan():
    diagnostic = build_worker_diagnostic(_record())
    assert diagnostic["recovery"] == {
        "outcome": "no_recoverable_execution",
        "deferred_this_cycle": False,
        "deferred_total": 1,
        "observed_at": "2026-12-25T10:00:00+00:00",
        "error_type": "HarnessWorkerError",
        "error": "execution requires manual reconciliation",
    }
    assert diagnostic["severity"] == "warning"
    assert "Do not redispatch" in diagnostic["recommended_action"]


def test_diagnostic_reports_stale_live_process_without_claiming_it_stopped():
    record = _record(heartbeat_stale=True)
    diagnostic = build_worker_diagnostic(record)
    assert diagnostic["status"] == "stale"
    assert diagnostic["severity"] == "warning"
    assert diagnostic["process"]["alive"] is True
    assert "heartbeat is stale" in diagnostic["summary"]
    assert "Do not redispatch" in diagnostic["recommended_action"]


def test_diagnostic_reports_dead_process_with_nonterminal_service_state():
    record = _record(process_alive=False)
    diagnostic = build_worker_diagnostic(record)
    assert diagnostic["status"] == "stale"
    assert diagnostic["severity"] == "critical"
    assert "not alive" in diagnostic["summary"]
    assert "native-execution evidence" in diagnostic["recommended_action"]


def test_diagnostic_marks_suspected_stuck_active_execution():
    record = _record()
    record["health"]["worker"]["active_sessions"][0]["classification"] = "suspected_stuck"
    diagnostic = build_worker_diagnostic(record)
    assert diagnostic["severity"] == "warning"
    assert diagnostic["active_executions"][0]["classification"] == "suspected_stuck"


def test_diagnostic_bounds_text_and_omits_unapproved_session_fields():
    record = _record()
    record["service"]["last_recovery_error"] = "x" * 2000
    record["health"]["worker"]["active_sessions"][0]["execution_id"] = "private-execution-id"
    diagnostic = build_worker_diagnostic(record)
    assert len(diagnostic["recovery"]["error"]) == 800
    assert "execution_id" not in diagnostic["active_executions"][0]
    assert "private-execution-id" not in render_worker_diagnostic(diagnostic)


def test_stopped_worker_is_healthy_and_human_output_is_concise():
    record = _record(process_alive=False)
    record["service"].update({
        "state": "stopped",
        "active_execution_count": 0,
        "last_recovery_error": None,
        "last_recovery_error_type": None,
        "last_recovery_outcome": "reattached",
    })
    record["health"]["worker"]["active_sessions"] = []
    diagnostic = build_worker_diagnostic(record)
    assert diagnostic["severity"] == "healthy"
    output = render_worker_diagnostic(diagnostic)
    assert "Status: stopped (healthy)" in output
    assert "Recovery: reattached" in output
    assert "Recommended action:" in output


def test_diagnostic_warns_for_service_failures_and_degraded_execution_health():
    record = _record()
    record["service"]["last_recovery_error"] = None
    record["service"]["last_recovery_error_type"] = None
    record["service"]["last_error"] = "HarnessWorkerError"
    record["service"]["consecutive_failures"] = 2
    record["health"]["worker"]["health"] = "degraded"

    diagnostic = build_worker_diagnostic(record)
    assert diagnostic["severity"] == "warning"
    assert "consecutive failures" in diagnostic["summary"] or "recorded error" in diagnostic["summary"]
    assert diagnostic["execution_health"]["state"] == "degraded"



@pytest.mark.parametrize(
    ("state", "ready", "alive", "expected_summary", "expected_action"),
    [
        ("starting", False, True, "startup readiness has not been confirmed", "worker start --wait"),
        ("running", False, True, "readiness flag is false", "Do not dispatch work"),
        ("stopping", False, True, "graceful shutdown", "worker stop --wait"),
        ("stopped", False, True, "process is still alive", "confirm it with worker stop --wait"),
    ],
)
def test_diagnostic_does_not_report_incomplete_lifecycle_as_healthy(
    state, ready, alive, expected_summary, expected_action,
):
    record = _record(process_alive=alive)
    record["service"].update({"state": state, "ready": ready})
    diagnostic = build_worker_diagnostic(record)

    assert diagnostic["severity"] == "warning"
    assert expected_summary in diagnostic["summary"]
    assert expected_action in diagnostic["recommended_action"]
    assert diagnostic["service"]["ready"] is False


def test_diagnostic_keeps_cleanly_stopped_exited_worker_healthy():
    record = _record(process_alive=False)
    record["service"].update({
        "state": "stopped",
        "ready": False,
        "active_execution_count": 0,
        "last_recovery_error": None,
        "last_recovery_error_type": None,
        "last_recovery_outcome": "not_attempted",
    })
    record["health"]["worker"]["active_sessions"] = []

    diagnostic = build_worker_diagnostic(record)

    assert diagnostic["severity"] == "healthy"
    assert diagnostic["summary"] == "Worker is cleanly stopped."
