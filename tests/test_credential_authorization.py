import pytest

from core.credentials.authorization import (
    CredentialAuthorizationError,
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)


class Policy:
    def __init__(self, result=True):
        self.result = result
        self.calls = []

    def authorize(self, request):
        self.calls.append(request)
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def request(**overrides):
    values = {
        "credential_id": "openai",
        "execution_id": "execution-1",
        "role": "executor",
        "harness": "codex",
        "operation": "resolve",
        "requester_id": "agent-1",
        "requester_kind": "agent",
        "project_id": "project-1",
        "task_id": "task-1",
    }
    values.update(overrides)
    return CredentialAuthorizationRequest(**values)


def authorizer(result=True):
    return CredentialAuthorizer(
        user_policy=Policy(result),
        project_policy=Policy(result),
        task_policy=Policy(result),
        harness_policy=Policy(result),
    )


def test_all_four_layers_must_allow():
    result = authorizer().authorize(request())
    assert result.authorized is True
    assert result.evaluated_layers == CredentialAuthorizer.LAYERS
    assert result.denied_layers == ()


@pytest.mark.parametrize("layer", CredentialAuthorizer.LAYERS)
def test_each_layer_can_deny(layer):
    policies = {
        name: Policy(name != layer)
        for name in CredentialAuthorizer.LAYERS
    }
    checker = CredentialAuthorizer(**{
        f"{name}_policy": policy
        for name, policy in policies.items()
    })
    result = checker.authorize(request())
    assert result.authorized is False
    assert result.denied_layers == (layer,)


@pytest.mark.parametrize("layer", CredentialAuthorizer.LAYERS)
def test_missing_policy_denies(layer):
    policies = {
        f"{name}_policy": Policy()
        for name in CredentialAuthorizer.LAYERS
        if name != layer
    }
    result = CredentialAuthorizer(**policies).authorize(request())
    assert result.authorized is False
    assert layer in result.denied_layers


@pytest.mark.parametrize("value", [None, 1, "allow", [], object()])
def test_only_literal_true_allows(value):
    result = authorizer(value).authorize(request())
    assert result.authorized is False
    assert result.denied_layers == CredentialAuthorizer.LAYERS


def test_policy_exception_denies_without_leaking_exception():
    policies = {
        f"{name}_policy": Policy()
        for name in CredentialAuthorizer.LAYERS
    }
    policies["project_policy"] = Policy(
        RuntimeError("sensitive internal detail")
    )
    result = CredentialAuthorizer(**policies).authorize(request())
    assert result.authorized is False
    assert result.denied_layers == ("project",)
    assert "sensitive internal detail" not in result.reason


def test_all_layers_are_evaluated_after_denial():
    policies = {
        name: Policy(name != "user")
        for name in CredentialAuthorizer.LAYERS
    }
    checker = CredentialAuthorizer(**{
        f"{name}_policy": policy
        for name, policy in policies.items()
    })
    checker.authorize(request())
    assert all(len(policy.calls) == 1 for policy in policies.values())


def test_agent_cannot_self_approve():
    result = CredentialAuthorizer().authorize(request())
    assert result.authorized is False


def test_request_is_immutable():
    item = request()
    with pytest.raises(AttributeError):
        item.credential_id = "other"


@pytest.mark.parametrize(
    "field,value",
    [
        ("credential_id", ""),
        ("execution_id", ""),
        ("role", ""),
        ("harness", ""),
        ("operation", ""),
        ("requester_id", ""),
        ("requester_kind", "agent-approved"),
        ("project_id", ""),
        ("task_id", ""),
    ],
)
def test_invalid_request_fields(field, value):
    with pytest.raises(CredentialAuthorizationError):
        request(**{field: value})


def test_invalid_request_object():
    with pytest.raises(CredentialAuthorizationError):
        CredentialAuthorizer().authorize(object())


def test_invalid_policy_interface():
    with pytest.raises(CredentialAuthorizationError):
        CredentialAuthorizer(user_policy=object())
