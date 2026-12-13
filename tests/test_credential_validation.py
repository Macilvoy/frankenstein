import json

import pytest

from core.credentials.authorization import (
    CredentialAuthorizationRequest,
    CredentialAuthorizer,
)
from core.credentials.audit_storage import CredentialAuditStorage
from core.credentials.providers import (
    CredentialValue,
    EnvironmentCredentialProvider,
)
from core.credentials.references import (
    CredentialReference,
    CredentialReferenceRegistry,
)
from core.credentials.scope import CredentialProviderRegistry
from core.credentials.validation import (
    CredentialValidationError,
    CredentialValidationService,
)


class AllowPolicy:
    def authorize(self, request):
        return True


class DenyPolicy:
    def authorize(self, request):
        return False


def request(kind="human", project_id=None):
    return CredentialAuthorizationRequest(
        credential_id="openai",
        execution_id="execution-1",
        role="executor",
        harness="codex",
        operation="validate",
        requester_id="tester",
        requester_kind=kind,
        project_id=project_id,
    )


def reference(scope="user-global", provider="env"):
    return CredentialReference(
        id="openai",
        scope=scope,
        provider=provider,
        key="TEST_SECRET",
    )


def authorizer(denied=None):
    policies = {
        name: AllowPolicy()
        for name in CredentialAuthorizer.LAYERS
    }
    if denied:
        policies[denied] = DenyPolicy()
    return CredentialAuthorizer(**{
        f"{name}_policy": policy
        for name, policy in policies.items()
    })


def service(tmp_path, *, secret="test-secret-value",
            callback=None, denied=None, audit=None,
            ref=None, provider=None):
    ref = ref or reference()
    provider = provider or EnvironmentCredentialProvider(
        {"TEST_SECRET": secret}
    )
    audit = audit or CredentialAuditStorage(
        tmp_path / "audit", scope="user-global"
    )
    instance = CredentialValidationService(
        references=CredentialReferenceRegistry((ref,)),
        provider_registry=CredentialProviderRegistry((provider,)),
        authorizer=authorizer(denied),
        audit_storage=audit,
        authentication_test=callback,
    )
    return instance, audit, provider


def test_reference_validation_records_success(tmp_path):
    instance, audit, _ = service(tmp_path)

    assert instance.validate_reference("openai", request()) is True

    events = audit.verify()
    assert events[-1].event_type == "credential.validated"
    assert events[-1].outcome == "success"


@pytest.mark.parametrize("layer", CredentialAuthorizer.LAYERS)
def test_each_authorization_layer_can_deny_validation(tmp_path, layer):
    instance, audit, _ = service(tmp_path, denied=layer)

    with pytest.raises(CredentialValidationError):
        instance.validate_reference("openai", request())

    events = audit.verify()
    assert events[-1].event_type == "credential.authorization"
    assert events[-1].outcome == "denied"


def test_missing_reference_is_rejected(tmp_path):
    instance, _, _ = service(tmp_path)

    with pytest.raises(CredentialValidationError):
        instance.validate_reference("missing", request())


def test_project_audit_owner_must_match_reference(tmp_path):
    audit = CredentialAuditStorage(
        tmp_path / "project-audit",
        scope="project",
        owner_id="project-a",
    )
    instance, _, _ = service(
        tmp_path,
        ref=reference("project"),
        audit=audit,
    )

    with pytest.raises(CredentialValidationError):
        instance.validate_reference(
            "openai", request(project_id="project-b")
        )


@pytest.mark.parametrize("scope", ["task", "session"])
def test_task_and_session_scopes_are_not_accepted_by_current_audit_store(
    tmp_path, scope
):
    instance, _, _ = service(
        tmp_path,
        ref=reference(scope),
    )

    with pytest.raises(CredentialValidationError):
        instance.validate_reference("openai", request())


def test_provider_check_does_not_resolve_secret(tmp_path):
    class NoResolveProvider(EnvironmentCredentialProvider):
        def resolve(self, reference):
            raise AssertionError("Provider check must not resolve secrets.")

    provider = NoResolveProvider({"TEST_SECRET": "present"})
    instance, audit, _ = service(tmp_path, provider=provider)

    assert instance.check_provider("openai", request()) is True

    events = audit.verify()
    checks = [
        event for event in events
        if event.event_type == "credential.provider_checked"
    ]
    assert [event.outcome for event in checks] == ["started", "success"]


def test_missing_environment_variable_reports_unavailable(tmp_path):
    instance, audit, _ = service(tmp_path, secret="")

    assert instance.check_provider("openai", request()) is False

    assert audit.verify()[-1].reason_code == "provider_unavailable"


def test_provider_check_failure_is_audited(tmp_path):
    class BrokenProvider:
        provider_id = "env"

        def check_available(self, reference):
            raise RuntimeError("private provider failure")

        def resolve(self, reference):
            raise AssertionError("Must not resolve.")

    instance, audit, _ = service(
        tmp_path, provider=BrokenProvider()
    )

    assert instance.check_provider("openai", request()) is False
    assert audit.verify()[-1].outcome == "failure"


def test_authentication_requires_explicit_confirmation(tmp_path):
    calls = []
    instance, audit, provider = service(
        tmp_path,
        callback=lambda value: calls.append(value) or True,
    )

    with pytest.raises(CredentialValidationError):
        instance.test_authentication("openai", request())

    assert calls == []
    assert audit.verify() == ()


def test_authentication_requires_human_requester(tmp_path):
    calls = []
    instance, audit, _ = service(
        tmp_path,
        callback=lambda value: calls.append(value) or True,
    )

    with pytest.raises(CredentialValidationError):
        instance.test_authentication(
            "openai",
            request(kind="agent"),
            confirm_authentication_test=True,
        )

    assert calls == []
    assert audit.verify() == ()


def test_authentication_requires_configured_callback(tmp_path):
    instance, audit, _ = service(tmp_path)

    with pytest.raises(CredentialValidationError):
        instance.test_authentication(
            "openai",
            request(),
            confirm_authentication_test=True,
        )

    assert audit.verify() == ()


def test_authentication_resolves_only_after_start_event(tmp_path):
    observations = []
    audit = CredentialAuditStorage(
        tmp_path / "audit", scope="user-global"
    )

    class ObservingProvider(EnvironmentCredentialProvider):
        def resolve(self, reference):
            observations.append(
                [event.event_type for event in audit.verify()]
            )
            return super().resolve(reference)

    provider = ObservingProvider({"TEST_SECRET": "private-secret"})
    instance = CredentialValidationService(
        references=CredentialReferenceRegistry((reference(),)),
        provider_registry=CredentialProviderRegistry((provider,)),
        authorizer=authorizer(),
        audit_storage=audit,
        authentication_test=lambda value: value.reveal() == "private-secret",
    )

    assert instance.test_authentication(
        "openai",
        request(),
        confirm_authentication_test=True,
    ) is True

    assert observations == [["credential.authentication_tested"]]
    events = audit.verify()
    assert [event.outcome for event in events] == [
        "started", "success"
    ]


def test_authentication_denial_never_resolves_secret(tmp_path):
    class NoResolveProvider(EnvironmentCredentialProvider):
        def resolve(self, reference):
            raise AssertionError("Secret resolution must not occur.")

    instance, audit, _ = service(
        tmp_path,
        provider=NoResolveProvider({"TEST_SECRET": "private"}),
        callback=lambda value: True,
        denied="harness",
    )

    with pytest.raises(CredentialValidationError):
        instance.test_authentication(
            "openai",
            request(),
            confirm_authentication_test=True,
        )

    assert audit.verify()[-1].outcome == "denied"


def test_audit_start_failure_prevents_secret_resolution(tmp_path):
    class BrokenAudit:
        scope = "user-global"
        owner_id = None

        def append(self, **kwargs):
            raise OSError("private audit failure")

    class NoResolveProvider(EnvironmentCredentialProvider):
        def resolve(self, reference):
            raise AssertionError("Secret resolution must not occur.")

    instance, _, _ = service(
        tmp_path,
        provider=NoResolveProvider({"TEST_SECRET": "private"}),
        callback=lambda value: True,
        audit=BrokenAudit(),
    )

    with pytest.raises(CredentialValidationError):
        instance.test_authentication(
            "openai",
            request(),
            confirm_authentication_test=True,
        )


def test_authentication_callback_failure_is_safe_and_audited(tmp_path):
    secret = "highly-sensitive-secret"
    callback_error = "callback leaked " + secret

    def failing_callback(value):
        raise RuntimeError(callback_error)

    instance, audit, _ = service(
        tmp_path,
        secret=secret,
        callback=failing_callback,
    )

    assert instance.test_authentication(
        "openai",
        request(),
        confirm_authentication_test=True,
    ) is False

    raw_log = audit.path.read_text(encoding="utf-8")
    assert secret not in raw_log
    assert callback_error not in raw_log
    assert audit.verify()[-1].reason_code == "authentication_failed"


def test_successful_authentication_never_persists_secret(tmp_path):
    secret = "never-write-this-secret"
    instance, audit, _ = service(
        tmp_path,
        secret=secret,
        callback=lambda value: value.reveal() == secret,
    )

    assert instance.test_authentication(
        "openai",
        request(),
        confirm_authentication_test=True,
    ) is True

    raw_log = audit.path.read_text(encoding="utf-8")
    assert secret not in raw_log
    assert "CredentialValue" not in raw_log
    assert json.loads(raw_log.splitlines()[-1])["reason_code"] == (
        "authentication_succeeded"
    )
