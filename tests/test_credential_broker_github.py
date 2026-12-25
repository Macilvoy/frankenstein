import json

import pytest

from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.authorization import CredentialAuthorizer
from core.credentials.broker_github import (
    BrokerExecutionContext,
    BrokerOperationError,
    GitHubRepositoryMetadataOperation,
    GitHubRepositoryRegistration,
)
from core.credentials.leases import CredentialLeaseRegistry
from core.credentials.providers import EnvironmentCredentialProvider
from core.credentials.references import CredentialReference, CredentialReferenceRegistry
from core.credentials.resolver import CredentialResolver
from core.credentials.scope import CredentialProviderRegistry, CredentialScopeResolver


class Allow:
    def authorize(self, request):
        return True


class Deny:
    def authorize(self, request):
        return False


def make_operation(
    tmp_path, http_get, *, policy=None, secret="ghp-test-token-value",
    max_response_bytes=64 * 1024,
):
    registration = GitHubRepositoryRegistration(
        project_id="project-a",
        owner="ExampleOrg",
        repository="ExampleRepo",
        credential_id="github-token",
    )
    references = CredentialReferenceRegistry((
        CredentialReference(
            id="github-token",
            scope="project",
            provider="env",
            key="GITHUB_TOKEN",
        ),
    ))
    scope = CredentialScopeResolver(
        user_registry=CredentialReferenceRegistry(()),
        project_registries={"project-a": references},
    )
    authorizer = CredentialAuthorizer(
        user_policy=policy or Allow(),
        project_policy=Allow(),
        task_policy=Allow(),
        harness_policy=Allow(),
    )
    resolver = CredentialResolver(
        scope,
        authorizer,
        CredentialProviderRegistry((
            EnvironmentCredentialProvider({"GITHUB_TOKEN": secret}),
        )),
        lease_registry=CredentialLeaseRegistry(),
    )
    audit = CredentialAuditStorage(
        tmp_path / "audit", scope="project", owner_id="project-a"
    )
    operation = GitHubRepositoryMetadataOperation(
        registration=registration,
        resolver=resolver,
        audit_storage=audit,
        http_get=http_get,
        max_response_bytes=max_response_bytes,
    )
    context = BrokerExecutionContext(
        execution_id="execution-1",
        task_id="task-1",
        role="reviewer",
        harness="codex",
        requester_id="orchestrator",
        requester_kind="system",
        project_id="project-a",
    )
    return operation, context, audit


def good_response():
    return {
        "id": 123,
        "full_name": "ExampleOrg/ExampleRepo",
        "private": True,
        "default_branch": "main",
        "archived": False,
        "visibility": "private",
        "html_url": "https://example.invalid/private",
        "description": "not exposed",
    }


def test_success_uses_fixed_get_and_returns_allowlisted_metadata(tmp_path):
    calls = []

    def http_get(url, headers, timeout):
        calls.append((url, dict(headers), timeout))
        return 200, {"Content-Type": "application/json; charset=utf-8"}, json.dumps(good_response()).encode()

    operation, context, audit = make_operation(tmp_path, http_get)
    result = operation.execute({}, context=context)

    assert dict(result) == {
        "repository_id": 123,
        "full_name": "exampleorg/examplerepo",
        "private": True,
        "default_branch": "main",
        "archived": False,
        "visibility": "private",
    }
    assert calls[0][0] == "https://api.github.com/repos/exampleorg/examplerepo"
    assert calls[0][1]["Authorization"] == "Bearer ghp-test-token-value"
    assert calls[0][1]["X-GitHub-Api-Version"] == "2022-11-28"
    assert calls[0][2] == 5.0
    assert audit.verify()[-1].event_type == "credential.broker_operation"
    assert audit.verify()[-1].outcome == "success"
    assert "ghp-test-token-value" not in repr(result)


def test_extra_arguments_are_rejected_without_network_access(tmp_path):
    def forbidden(*args):
        pytest.fail("Network access must not occur.")

    operation, context, _ = make_operation(tmp_path, forbidden)
    with pytest.raises(BrokerOperationError, match="invalid_arguments"):
        operation.execute({"repository": "attacker/selected"}, context=context)


def test_project_binding_mismatch_is_rejected(tmp_path):
    def forbidden(*args):
        pytest.fail("Network access must not occur.")

    operation, context, _ = make_operation(tmp_path, forbidden)
    wrong = BrokerExecutionContext(
        execution_id=context.execution_id,
        task_id=context.task_id,
        role=context.role,
        harness=context.harness,
        requester_id=context.requester_id,
        requester_kind=context.requester_kind,
        project_id="another-project",
    )
    with pytest.raises(BrokerOperationError, match="project_binding_mismatch"):
        operation.execute({}, context=wrong)


def test_authorization_denial_prevents_network_access(tmp_path):
    def forbidden(*args):
        pytest.fail("Network access must not occur after denial.")

    operation, context, audit = make_operation(tmp_path, forbidden, policy=Deny())
    with pytest.raises(BrokerOperationError, match="credential_denied"):
        operation.execute({}, context=context)
    events = audit.verify()
    assert events[0].outcome == "started"
    assert events[-1].outcome == "denied"


@pytest.mark.parametrize("status,headers,body", [
    (302, {"Content-Type": "application/json"}, b"{}"),
    (401, {"Content-Type": "application/json"}, b"{}"),
    (200, {"Content-Type": "text/plain"}, b"{}"),
    (200, {"Content-Type": "application/json"}, b'{"id":1,"id":2}'),
    (200, {"Content-Type": "application/json"}, b"not-json"),
])
def test_invalid_http_or_json_response_fails_closed(tmp_path, status, headers, body):
    operation, context, _ = make_operation(
        tmp_path, lambda *_: (status, headers, body)
    )
    with pytest.raises(BrokerOperationError):
        operation.execute({}, context=context)


def test_repository_identity_mismatch_is_rejected(tmp_path):
    payload = good_response()
    payload["full_name"] = "attacker/other"
    operation, context, _ = make_operation(
        tmp_path,
        lambda *_: (200, {"Content-Type": "application/json"}, json.dumps(payload).encode()),
    )
    with pytest.raises(BrokerOperationError, match="repository_identity_mismatch"):
        operation.execute({}, context=context)


def test_response_limit_is_enforced(tmp_path):
    operation, context, _ = make_operation(
        tmp_path,
        lambda *_: (200, {"Content-Type": "application/json"}, b"x" * 2048),
        max_response_bytes=1024,
    )
    with pytest.raises(BrokerOperationError, match="provider_response_too_large"):
        operation.execute({}, context=context)


def test_secret_in_allowed_output_is_rejected(tmp_path):
    secret = "ghp-test-token-value"
    payload = good_response()
    payload["default_branch"] = secret
    operation, context, _ = make_operation(
        tmp_path,
        lambda *_: (200, {"Content-Type": "application/json"}, json.dumps(payload).encode()),
        secret=secret,
    )
    with pytest.raises(BrokerOperationError, match="sensitive_result_rejected"):
        operation.execute({}, context=context)


def test_registration_rejects_path_injection():
    with pytest.raises(ValueError):
        GitHubRepositoryRegistration(
            project_id="project-a",
            owner="example",
            repository="../other",
            credential_id="github-token",
        )


def test_audit_failure_prevents_provider_and_network_access(tmp_path):
    def forbidden(*args):
        pytest.fail("Network access must not occur when audit is unavailable.")

    operation, context, _ = make_operation(tmp_path, forbidden)
    operation.audit_storage.append = lambda **kwargs: (_ for _ in ()).throw(RuntimeError())
    with pytest.raises(BrokerOperationError, match="audit_unavailable"):
        operation.execute({}, context=context)
