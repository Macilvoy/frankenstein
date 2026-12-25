"""Safe, read-only interpretation of the worker status snapshot.

The diagnostic is advisory. Durable task/attempt state and adapter-specific
execution identity remain authoritative; this module never initiates recovery.
"""
from __future__ import annotations

from typing import Any


def _bounded_text(value: Any, *, limit: int = 800) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = " ".join(value.split())
    return normalized[:limit] or None


def build_worker_diagnostic(record: dict[str, Any]) -> dict[str, Any]:
    """Build a stable, JSON-serializable operator view from a status record."""
    service = record.get("service")
    if not isinstance(service, dict):
        service = {}
    health = record.get("health")
    if not isinstance(health, dict):
        health = {}
    worker_health = health.get("worker")
    if not isinstance(worker_health, dict):
        worker_health = {}

    state = _bounded_text(service.get("state"), limit=64) or "unknown"
    process_alive = record.get("process_alive") is True
    heartbeat_stale = record.get("heartbeat_stale") is True
    terminal = state in {"stopped", "failed"}
    stale = not terminal and (heartbeat_stale or not process_alive)
    status = "stale" if stale else state

    recovery_outcome = _bounded_text(
        service.get("last_recovery_outcome"), limit=64
    ) or "not_attempted"
    recovery_error = _bounded_text(service.get("last_recovery_error"))
    recovery_error_type = _bounded_text(
        service.get("last_recovery_error_type"), limit=128
    )
    active_sessions = []
    raw_sessions = worker_health.get("active_sessions")
    if isinstance(raw_sessions, list):
        for item in raw_sessions[:32]:
            if not isinstance(item, dict):
                continue
            active_sessions.append({
                "task_id": _bounded_text(item.get("task_id"), limit=128),
                "attempt_id": _bounded_text(item.get("attempt_id"), limit=128),
                "execution_status": _bounded_text(item.get("execution_status"), limit=64),
                "classification": _bounded_text(item.get("classification"), limit=64) or "unknown",
                "age_seconds": item.get("age_seconds") if isinstance(item.get("age_seconds"), (int, float)) and not isinstance(item.get("age_seconds"), bool) else None,
                "intervention": _bounded_text(item.get("intervention"), limit=64) or "none",
            })

    service_error = _bounded_text(service.get("last_error"))
    consecutive_failures = service.get("consecutive_failures", 0)
    if not isinstance(consecutive_failures, int) or isinstance(consecutive_failures, bool):
        consecutive_failures = 0
    worker_health_state = _bounded_text(worker_health.get("health"), limit=64) or "unknown"

    severity = "healthy"
    summary = "Worker status is current; no recovery blocker is reported."
    action = "No intervention indicated. Continue normal monitoring."
    ready = service.get("ready") is True
    if stale:
        severity = "critical" if not process_alive else "warning"
        summary = (
            "The worker process is not alive but its last service state was non-terminal."
            if not process_alive
            else "The worker process exists, but its status heartbeat is stale."
        )
        action = (
            "Inspect worker logs and authoritative task/attempt plus native-execution evidence before starting a replacement. Do not redispatch or terminate a native process based only on this status record."
        )
    elif state == "failed":
        severity = "error"
        summary = "The worker service entered a failed state."
        action = "Review the reported service error and worker logs. Before restarting, verify any persisted active execution against its adapter identity; do not create a replacement task attempt manually."
    elif state == "stopped" and process_alive:
        severity = "warning"
        summary = "The worker published a stopped state, but its process is still alive."
        action = "Wait for process exit and confirm it with worker stop --wait before starting a replacement or uninstalling the scheduled task. Do not force-terminate active native executions."
    elif state == "starting":
        severity = "warning"
        summary = "The worker process is alive, but startup readiness has not been confirmed."
        action = "Wait for a fresh running, ready snapshot with worker start --wait. Inspect startup logs if readiness does not arrive; do not treat this snapshot as ready."
    elif state == "stopping":
        severity = "warning"
        summary = "The worker is performing a graceful shutdown and has not confirmed process exit."
        action = "Allow graceful shutdown to finish and confirm process exit with worker stop --wait. Do not force-terminate active native executions."
    elif state == "running" and not ready:
        severity = "warning"
        summary = "The worker reports running, but its readiness flag is false."
        action = "Do not dispatch work based on this snapshot. Wait for worker start --wait to confirm a fresh ready state and inspect startup diagnostics if it times out."
    elif recovery_outcome == "deferred" or recovery_error:
        severity = "warning"
        summary = "At least one task-scoped recovery remains deferred."
        action = "Use the recovery diagnostic and authoritative task/attempt plus adapter identity evidence to investigate. Do not redispatch, kill a native process, release a lease, or discard execution evidence solely because recovery was deferred."
    elif service_error or consecutive_failures > 0:
        severity = "warning"
        summary = "The worker service has a recorded error or consecutive failures."
        action = "Review the service error and worker logs. Confirm persisted task/attempt and native execution identity before lifecycle intervention."
    elif worker_health_state == "degraded" or any(item["classification"] in {"suspected_stuck", "terminal_pending_reconciliation", "unknown"} for item in active_sessions):
        severity = "warning"
        summary = "The execution health snapshot is degraded or an active execution needs closer inspection."
        action = "Inspect the listed task and attempt using persisted progress/events and adapter-specific execution identity. This health classification does not authorize process termination or redispatch."
    elif state == "stopped":
        summary = "Worker is cleanly stopped."
        action = "No action required unless more work needs to be processed."
    elif state not in {"running"}:
        severity = "warning"
        summary = f"Worker lifecycle state is {state!r}; health cannot be confirmed."
        action = "Inspect worker logs and the persisted status record before taking lifecycle action."

    return {
        "worker_id": _bounded_text(record.get("worker_id"), limit=128),
        "status": status,
        "severity": severity,
        "summary": summary,
        "recommended_action": action,
        "process": {
            "pid": record.get("pid"),
            "alive": process_alive,
            "heartbeat_age_seconds": record.get("heartbeat_age_seconds"),
            "heartbeat_stale": heartbeat_stale,
        },
        "service": {
            "state": state,
            "ready": service.get("ready") is True,
            "active_execution_count": service.get("active_execution_count", 0),
            "consecutive_failures": service.get("consecutive_failures", 0),
            "last_error": service_error,
            "can_exit": service.get("can_exit") is True,
        },
        "execution_health": {
            "state": worker_health_state,
            "checked_at": _bounded_text(worker_health.get("checked_at"), limit=64),
            "stuck_after_seconds": worker_health.get("stuck_after_seconds"),
        },
        "recovery": {
            "outcome": recovery_outcome,
            "deferred_this_cycle": service.get("recovery_deferred") is True,
            "deferred_total": service.get("deferred_recoveries", 0),
            "observed_at": _bounded_text(service.get("last_recovery_at"), limit=64),
            "error_type": recovery_error_type,
            "error": recovery_error,
        },
        "active_executions": active_sessions,
    }


def render_worker_diagnostic(diagnostic: dict[str, Any]) -> str:
    """Render a concise human-readable worker diagnosis."""
    process = diagnostic["process"]
    service = diagnostic["service"]
    recovery = diagnostic["recovery"]
    lines = [
        f"Worker: {diagnostic.get('worker_id') or 'unknown'}",
        f"Status: {diagnostic['status']} ({diagnostic['severity']})",
        f"PID: {process.get('pid')} | alive={process.get('alive')}",
        f"Heartbeat: {process.get('heartbeat_age_seconds')}s | stale={process.get('heartbeat_stale')}",
        f"Service: {service.get('state')} | ready={service.get('ready')} | active={service.get('active_execution_count')} | consecutive_failures={service.get('consecutive_failures')}",
        f"Recovery: {recovery.get('outcome')} | deferred_total={recovery.get('deferred_total')} | deferred_this_cycle={recovery.get('deferred_this_cycle')}",
    ]
    if recovery.get("observed_at"):
        lines.append(f"Recovery observed at: {recovery['observed_at']}")
    if recovery.get("error_type") or recovery.get("error"):
        lines.append(
            "Recovery error: "
            + " ".join(
                value for value in (recovery.get("error_type"), recovery.get("error"))
                if value
            )
        )
    if service.get("last_error"):
        lines.append(f"Service error: {service['last_error']}")
    lines.append(f"Diagnosis: {diagnostic['summary']}")
    lines.append(f"Recommended action: {diagnostic['recommended_action']}")
    for item in diagnostic["active_executions"]:
        lines.append(
            "Active execution: "
            f"task={item.get('task_id')} attempt={item.get('attempt_id')} "
            f"status={item.get('execution_status')} "
            f"classification={item.get('classification')} "
            f"age={item.get('age_seconds')}s"
        )
    return "\n".join(lines)
