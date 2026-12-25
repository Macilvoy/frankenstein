import pytest

from core.credentials.delivery import HarnessCredentialCapabilities
from core.credentials.leases import CredentialLease
from core.credentials.preparation import prepare_credential_delivery
from core.credentials.providers import CredentialValue
from integrations.codex import CodexAdapter
from integrations.contracts import HarnessExecutionError, HarnessExecutionRequest


def test_codex_rejects_unverified_managed_credential_delivery(
    tmp_path, monkeypatch
):
    secret = "codex-managed-secret-value"
    lease = CredentialLease(
        execution_id="codex-credential-execution",
        harness_id="codex",
        credentials={"token": CredentialValue(secret)},
        allowed_credential_ids=frozenset({"token"}),
    )
    capabilities = HarnessCredentialCapabilities(
        harness_id="codex",
        supported_methods=frozenset({"environment"}),
        environment_allowlist=frozenset({"CODEX_TEST_TOKEN"}),
        subprocess_environment_control=True,
        prevents_model_context_exposure=True,
        execution_isolation=True,
    )
    delivery = prepare_credential_delivery(
        lease=lease,
        capabilities=capabilities,
        method="environment",
        credential_ids=("token",),
        environment_bindings={"token": "CODEX_TEST_TOKEN"},
    )

    def forbidden_popen(*_args, **_kwargs):
        pytest.fail("Codex must not start with an unverified credential channel.")

    monkeypatch.setattr("integrations.codex.subprocess.Popen", forbidden_popen)
    monkeypatch.setattr("integrations.codex._execution_data_root", lambda: tmp_path)
    adapter = CodexAdapter(executable="codex-test")
    request = HarnessExecutionRequest(
        task_id="task-codex-secret",
        attempt_id="attempt-codex-secret",
        role_id="implementer",
        prompt="Run the task",
        execution_id="codex-credential-execution",
        prepared_credentials=delivery,
    )

    with pytest.raises(HarnessExecutionError, match="verified model-isolated"):
        adapter.start(request)

    assert lease.closed
    assert not (tmp_path / "codex-credential-execution").exists()


@pytest.mark.parametrize(
    "execution_id",
    ["../outside", "..\\outside", "/absolute", "two/parts", "contains space", ""],
)
def test_execution_request_rejects_unsafe_storage_identifiers(execution_id):
    with pytest.raises(ValueError, match="execution_id"):
        HarnessExecutionRequest(
            task_id="task",
            attempt_id="attempt",
            role_id="implementer",
            prompt="test",
            execution_id=execution_id,
        )
