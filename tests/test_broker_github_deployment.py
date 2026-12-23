import json

import pytest

from core.credentials.broker_github_deployment import (
    GitHubBrokerDeploymentError,
    create_project_github_repository_metadata_operation,
)
from core.credentials.authorization import CredentialAuthorizationRequest
from core.credentials.broker_github_deployment import (\n    initialize_project_github_broker_credential,\n    revoke_project_github_broker_credential,\n)
from core.credentials.providers import EnvironmentCredentialProvider


def _write_configs(tmp_path, *, credential_scope="project", include_project_rule=True):
    references = {
        "schema_version": 1,
        "credentials": {
            "github-read": {
                "scope": credential_scope,
                "provider": "env",
                "key": "GITHUB_READ_TOKEN",
            },
        },
    }
    project_rule = {
        "project_id": "project-1",
        "credential_id": "github-read",
        "operation": "github.repository.read_metadata.v1",
        "role": "reviewer",
        "harness": "hermes",
    }
    if not include_project_rule:
        project_rule["project_id"] = "another-project"
    user_rule = {
        "credential_id": "github-read", "requester_id": "frankenstein-worker",
        "requester_kind": "system", "operation": "github.repository.read_metadata.v1",
        "role": "reviewer", "harness": "hermes",
    }
    task_rule = {
        "task_id": "task-1", "project_id": "project-1",
        "credential_id": "github-read", "operation": "github.repository.read_metadata.v1",
        "role": "reviewer", "harness": "hermes",
    }
    harness_rule = {
        "harness": "hermes", "credential_id": "github-read",
        "operation": "github.repository.read_metadata.v1", "role": "reviewer",
    }
    policies = {
        "schema_version": 1,
        "layers": {
            "user": {"allow": [user_rule, {**user_rule, "operation": "initialize"}, {**user_rule, "operation": "revoke"}]},
            "project": {"allow": [project_rule, {**project_rule, "operation": "initialize"}, {**project_rule, "operation": "revoke"}]},
            "task": {"allow": [task_rule, {**task_rule, "operation": "initialize"}, {**task_rule, "operation": "revoke"}]},
            "harness": {"allow": [harness_rule, {**harness_rule, "operation": "initialize"}, {**harness_rule, "operation": "revoke"}]},
        },
    }
    references_path = tmp_path / "credential-references.json"
    policies_path = tmp_path / "credential-policies.json"
    references_path.write_text(json.dumps(references), encoding="utf-8")
    policies_path.write_text(json.dumps(policies), encoding="utf-8")
    return references_path, policies_path


def _compose(tmp_path, *, credential_scope="project", include_project_rule=True):
    references_path, policies_path = _write_configs(
        tmp_path,
        credential_scope=credential_scope,
        include_project_rule=include_project_rule,
    )
    return create_project_github_repository_metadata_operation(
        project_id="project-1",
        owner="example-owner",
        repository="example-repo",
        credential_id="github-read",
        references_config=references_path,
        authorization_policy_config=policies_path,
        providers=(EnvironmentCredentialProvider({"GITHUB_READ_TOKEN": "test-secret"}),),
        lifecycle_directory=tmp_path / "lifecycle",
        audit_directory=tmp_path / "audit",
        http_get=lambda *_: (500, {}, b""),
    )


def test_deployment_composes_only_the_requested_project_credential(tmp_path):
    operation = _compose(tmp_path)

    assert operation.registration.project_id == "project-1"
    assert operation.registration.credential_id == "github-read"
    project_registry = operation.resolver.scope_resolver._project_registries["project-1"]
    assert tuple(reference.id for reference in project_registry) == ("github-read",)
    assert operation.audit_storage.scope == "project"
    assert operation.audit_storage.owner_id == "project-1"
    assert operation.resolver.lifecycle_storages["project"].owner_id == "project-1"
    assert operation.resolver.provider_registry.provider_ids == ("env",)


def test_deployment_rejects_non_project_credential_reference(tmp_path):
    with pytest.raises(GitHubBrokerDeploymentError):
        _compose(tmp_path, credential_scope="user-global")


def test_deployment_requires_project_policy_for_exact_operation(tmp_path):
    with pytest.raises(GitHubBrokerDeploymentError):
        _compose(tmp_path, include_project_rule=False)


def test_deployment_rejects_missing_explicit_provider(tmp_path):
    references_path, policies_path = _write_configs(tmp_path)
    with pytest.raises(GitHubBrokerDeploymentError):
        create_project_github_repository_metadata_operation(
            project_id="project-1",
            owner="example-owner",
            repository="example-repo",
            credential_id="github-read",
            references_config=references_path,
            authorization_policy_config=policies_path,
            providers=(),
            lifecycle_directory=tmp_path / "lifecycle",
            audit_directory=tmp_path / "audit",
        )


def _initialization_request(**overrides):
    values = {
        "credential_id": "github-read",
        "execution_id": "credential-bootstrap",
        "role": "reviewer",
        "harness": "hermes",
        "operation": "initialize",
        "requester_id": "frankenstein-worker",
        "requester_kind": "system",
        "project_id": "project-1",
        "task_id": "task-1",
    }
    values.update(overrides)
    return CredentialAuthorizationRequest(**values)


def test_broker_credential_requires_explicit_authorized_initialization(tmp_path):
    operation = _compose(tmp_path)
    record = initialize_project_github_broker_credential(
        operation=operation, request=_initialization_request()
    )

    assert record.status == "active"
    assert record.last_operation == "created"


def test_broker_credential_initialization_rejects_mismatched_project(tmp_path):
    operation = _compose(tmp_path)
    with pytest.raises(GitHubBrokerDeploymentError):
        initialize_project_github_broker_credential(
            operation=operation,
            request=_initialization_request(project_id="another-project"),
        )


def test_broker_credential_initialization_requires_policy_permission(tmp_path):
    operation = _compose(tmp_path)
    with pytest.raises(GitHubBrokerDeploymentError):
        initialize_project_github_broker_credential(
            operation=operation,
            request=_initialization_request(requester_id="untrusted-process"),
        )


def test_broker_credential_revocation_is_explicit_and_persistent(tmp_path):
    operation = _compose(tmp_path)
    initialize_project_github_broker_credential(
        operation=operation, request=_initialization_request()
    )
    values = {
        "credential_id": "github-read",
        "execution_id": "credential-revoke",
        "role": "reviewer",
        "harness": "hermes",
        "operation": "revoke",
        "requester_id": "frankenstein-worker",
        "requester_kind": "system",
        "project_id": "project-1",
        "task_id": "task-1",
    }
    record = revoke_project_github_broker_credential(
        operation=operation, request=CredentialAuthorizationRequest(**values)
    )

    assert record.status == "revoked"
    assert record.last_operation == "revoked"
