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
        "native_session_affinity.reserve",
        "native_session_affinity.record",
        "native_session_affinity.finish",
        "native_session_affinity.get",
    }

    assert required <= _ALLOWED_OPERATIONS


def test_local_database_runtime_does_not_allow_arbitrary_database_operations():
    assert "task.raw_sql" not in _ALLOWED_OPERATIONS
    assert "credential.export" not in _ALLOWED_OPERATIONS


def test_execution_storage_operations_are_authorized_by_all_credential_policy_layers():
    import json
    from pathlib import Path

    from core.credentials.authorization import CredentialAuthorizationRequest
    from core.credentials.policy_config import credential_policies_from_data

    config_path = (
        Path(__file__).resolve().parents[1]
        / "config"
        / "credential-authorization-policy.json"
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    policies = credential_policies_from_data(config)
    operations = {
        "execution_artifact.list",
        "execution_artifact.read",
        "execution_artifact.save",
        "execution_result.read",
        "execution_result.save",
        "native_session_affinity.reserve",
        "native_session_affinity.record",
        "native_session_affinity.finish",
        "native_session_affinity.get",
    }

    for operation in operations:
        request = CredentialAuthorizationRequest(
            credential_id="pg0",
            execution_id="execution-storage-policy-test",
            role="system",
            harness="frankenstein",
            operation=operation,
            requester_id="frankenstein-local",
            requester_kind="system",
            project_id="frankenstein-system",
            task_id="frankenstein-orchestration",
        )
        assert all(
            policy.authorize(request) is True
            for policy in policies.values()
        ), operation


def test_local_database_runtime_allows_every_control_store_connection_purpose():
    required = {
        "control.operation.create",
        "control.operation.create_running",
        "control.operation.read",
        "control.operation.reconnect",
        "control.operations.list",
        "control.operation.exclusive_lock",
        "control.operation.transition",
        "control.event.append",
        "control.events.read",
    }
    assert required <= _ALLOWED_OPERATIONS


def test_control_store_operations_are_authorized_by_every_credential_policy_layer():
    import json
    from pathlib import Path

    from core.credentials.authorization import CredentialAuthorizationRequest
    from core.credentials.policy_config import credential_policies_from_data

    config_path = (
        Path(__file__).resolve().parents[1]
        / "config"
        / "credential-authorization-policy.json"
    )
    config = json.loads(config_path.read_text(encoding="utf-8"))
    policies = credential_policies_from_data(config)
    operations = {
        "control.operation.create",
        "control.operation.create_running",
        "control.operation.read",
        "control.operation.reconnect",
        "control.operations.list",
        "control.operation.exclusive_lock",
        "control.operation.transition",
        "control.event.append",
        "control.events.read",
    }
    for operation in operations:
        request = CredentialAuthorizationRequest(
            credential_id="pg0",
            execution_id="control-store-policy-test",
            role="system",
            harness="frankenstein",
            operation=operation,
            requester_id="frankenstein-local",
            requester_kind="system",
            project_id="frankenstein-system",
            task_id="frankenstein-orchestration",
        )
        assert all(policy.authorize(request) is True for policy in policies.values()), operation
