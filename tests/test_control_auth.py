from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core.control.auth import AuthenticatedControlAuthorizer
from core.control.contracts import ControlCommand
from core.policies.authorization import AuthenticatedPrincipal


class PrincipalProvider:
    def __init__(self, principal):
        self.principal = principal

    def resolve_current_principal(self):
        return self.principal


def _principal(*, subject="operator", expires_in=300):
    now = datetime.now(timezone.utc)
    return AuthenticatedPrincipal(
        issuer="local-test-identity",
        subject=subject,
        provider_id="test-provider",
        authenticated_at=now - timedelta(seconds=1),
        expires_at=now + timedelta(seconds=expires_in),
        authentication_method="test",
        assurance_level="test",
    )


def _command(*, actor="operator", payload=None):
    return ControlCommand(
        command_id="command-1",
        name="services.start",
        actor=actor,
        payload=payload or {"identifier": "postgresql"},
    )


def test_authenticated_control_authorizer_binds_actor_to_trusted_principal():
    seen = []
    authorizer = AuthenticatedControlAuthorizer(
        PrincipalProvider(_principal()),
        lambda command, principal: seen.append(principal.subject) or True,
    )

    assert authorizer(_command()) is True
    assert seen == ["operator"]
    assert authorizer(_command(actor="forged")) is False


def test_authenticated_control_authorizer_rejects_expired_or_future_identity():
    now = datetime.now(timezone.utc)
    expired = AuthenticatedPrincipal(
        issuer="issuer", subject="operator", provider_id="provider",
        authenticated_at=now - timedelta(minutes=2),
        expires_at=now - timedelta(minutes=1),
        authentication_method="test", assurance_level="test",
    )
    future = AuthenticatedPrincipal(
        issuer="issuer", subject="operator", provider_id="provider",
        authenticated_at=now + timedelta(minutes=1),
        expires_at=now + timedelta(minutes=2),
        authentication_method="test", assurance_level="test",
    )

    assert AuthenticatedControlAuthorizer(
        PrincipalProvider(expired), lambda command, principal: True,
    )(_command()) is False
    assert AuthenticatedControlAuthorizer(
        PrincipalProvider(future), lambda command, principal: True,
    )(_command()) is False


def test_authenticated_control_authorizer_fails_closed_on_sensitive_payload_or_policy_error():
    principal = _principal()
    authorizer = AuthenticatedControlAuthorizer(
        PrincipalProvider(principal), lambda command, identity: True,
    )
    sensitive = _command(payload={"api_key": "must-not-pass"})
    failing_policy = AuthenticatedControlAuthorizer(
        PrincipalProvider(principal),
        lambda command, identity: (_ for _ in ()).throw(RuntimeError("policy failed")),
    )

    assert authorizer(sensitive) is False
    assert failing_policy(_command()) is False


def test_sensitive_field_name_detects_namespaced_and_compound_credentials():
    from core.policies.authorization import is_sensitive_field_name

    for key in (
        "openai_api_key",
        "postgres-password",
        "oauth.refresh_token",
        "provider_client_secret",
        "signing_private_key",
        "database_connection_string",
        "service_authorization_header",
    ):
        assert is_sensitive_field_name(key) is True

    for key in ("service_name", "service_state", "token_countdown_label", "token_count", "environment_status_code"):
        assert is_sensitive_field_name(key) is False


def test_sensitive_field_name_redacts_token_namespaces_without_matching_token_metrics():
    from core.policies.authorization import is_sensitive_field_name

    assert is_sensitive_field_name("oauth_token") is True
    assert is_sensitive_field_name("provider_api_token") is True
    assert is_sensitive_field_name("token_value") is True
    assert is_sensitive_field_name("token_count") is False
    assert is_sensitive_field_name("token_countdown_label") is False
    assert is_sensitive_field_name("environment_status_code") is False


def test_sensitive_field_name_detects_common_session_and_identity_tokens():
    from core.policies.authorization import is_sensitive_field_name

    for key in (
        "session_token",
        "id_token",
        "bearer_token",
        "jwt_token",
        "worker_process_env",
    ):
        assert is_sensitive_field_name(key) is True
