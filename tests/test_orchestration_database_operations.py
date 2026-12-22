from core.orchestrator.bootstrap import _ALLOWED_OPERATIONS


def test_local_database_runtime_allows_every_implemented_repository_operation():
    required = {
        "task.create",
        "task.read",
        "task.transition",
        "task.retry.schedule",
        "task.event.append",
        "task.events",
        "task.analysis.propose",
        "task.analysis.approve",
        "task.approval.request",
        "task.approve",
        "task.reject",
        "task.authorization.fail",
        "task.authorization.revoke",
        "attempt.create",
        "attempt.prepare",
        "attempt.update",
        "attempt.list",
        "worker.claim",
        "worker.claim.authorized",
        "worker.peek",
        "worker.heartbeat",
        "worker.release",
        "worker.recovery",
        "worker.recovery.peek",
        "task.control.request",
        "task.control.poll",
        "task.control.acknowledge",
        "task.resume",
        "execution_artifact.list",
        "execution_artifact.read",
        "execution_artifact.save",
        "execution_result.read",
        "execution_result.save",
    }

    assert required <= _ALLOWED_OPERATIONS


def test_local_database_runtime_does_not_allow_arbitrary_database_operations():
    assert "task.raw_sql" not in _ALLOWED_OPERATIONS
    assert "credential.export" not in _ALLOWED_OPERATIONS
