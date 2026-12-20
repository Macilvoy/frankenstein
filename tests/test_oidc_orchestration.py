from types import SimpleNamespace

import pytest

from core.identity.oidc import OidcAuthenticatedPrincipalProvider, OidcIdentityConfig
import core.identity.orchestration as composition


class TokenSource:
    def get_current_id_token(self):
        return "opaque-test-token"


class SessionValidator:
    def validate_session(self, **_kwargs):
        return True


def make_config(**overrides):
    values = {
        "issuer": "https://identity.example.test",
        "audience": "frankenstein",
        "jwks_uri": "https://identity.example.test/.well-known/jwks.json",
        "provider_id": "example-oidc",
        "maximum_authentication_age_seconds": 420,
    }
    values.update(overrides)
    return OidcIdentityConfig(**values)


def test_oidc_composition_enforces_identity_at_repository_and_service_boundaries(
    monkeypatch,
):
    captured = {}

    class Repository:
        def __init__(self, database, **kwargs):
            captured["database"] = database
            captured["repository_kwargs"] = kwargs
            self.requires_authenticated_approvals = kwargs[
                "require_authenticated_approvals"
            ]

    class Service:
        def __init__(self, **kwargs):
            captured["service_kwargs"] = kwargs

    monkeypatch.setattr(composition, "PostgresTaskRepository", Repository)
    monkeypatch.setattr(composition, "OrchestrationService", Service)

    database = object()
    config = make_config()
    project_resolver = object()
    worker = SimpleNamespace(_project_authorization=project_resolver)
    controls = SimpleNamespace(_project_authorization=project_resolver)
    result = composition.build_oidc_orchestration_runtime(
        database=database,
        config=config,
        token_source=TokenSource(),
        session_validator=SessionValidator(),
        jwks_client=object(),
        worker_coordinator=worker,
        control_service=controls,
        require_approved_task_analysis=True,
        project_authorization_resolver=project_resolver,
    )

    assert isinstance(result.identity_provider, OidcAuthenticatedPrincipalProvider)
    assert result.task_repository is not None
    assert result.orchestration_service is not None
    assert captured["database"] is database
    repository_kwargs = captured["repository_kwargs"]
    assert repository_kwargs["authenticated_principal_provider"] is result.identity_provider
    assert repository_kwargs["require_authenticated_approvals"] is True
    assert repository_kwargs["maximum_approval_authentication_age_seconds"] == 420
    assert repository_kwargs["project_authorization_resolver"] is project_resolver

    service_kwargs = captured["service_kwargs"]
    assert service_kwargs["task_repository"] is result.task_repository
    assert service_kwargs["require_authenticated_approvals"] is True
    assert service_kwargs["project_authorization_resolver"] is project_resolver
    assert service_kwargs["require_approved_task_analysis"] is True
    assert service_kwargs["worker_coordinator"] is worker
    assert service_kwargs["control_service"] is controls


def test_oidc_composition_rejects_missing_database():
    with pytest.raises(ValueError, match="database is required"):
        composition.build_oidc_orchestration_runtime(
            database=None,
            config=make_config(),
            token_source=TokenSource(),
            session_validator=SessionValidator(),
        )


def test_oidc_composition_rejects_untrusted_configuration_type():
    with pytest.raises(TypeError, match="OidcIdentityConfig"):
        composition.build_oidc_orchestration_runtime(
            database=object(),
            config=SimpleNamespace(),
            token_source=TokenSource(),
            session_validator=SessionValidator(),
        )
