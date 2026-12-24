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


def test_control_command_policy_requires_explicit_command_and_trusted_provenance():
    from core.control.auth import ControlCommandPolicy

    policy = ControlCommandPolicy(
        allowed_commands={"operations.get", "operations.reconnect"},
        trusted_issuers={"windows-local-identity"},
        trusted_provider_ids={"windows-process-token"},
        allowed_subjects={"sid:S-1-5-21-100"},
    )
    trusted = AuthenticatedPrincipal(
        issuer="windows-local-identity", subject="sid:S-1-5-21-100",
        provider_id="windows-process-token",
        authenticated_at=datetime.now(timezone.utc) - timedelta(seconds=1),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=2),
        authentication_method="windows-access-token", assurance_level="local-process",
    )
    read = ControlCommand(command_id="read-1", name="operations.get", actor=trusted.subject,
                          payload={"operation_id": "op-1"})
    mutation = ControlCommand(command_id="mutate-1", name="operations.cancel", actor=trusted.subject,
                              payload={"operation_id": "op-1"})
    wrong_subject = AuthenticatedPrincipal(
        issuer=trusted.issuer, subject="sid:S-1-5-21-200", provider_id=trusted.provider_id,
        authenticated_at=trusted.authenticated_at, expires_at=trusted.expires_at,
        authentication_method=trusted.authentication_method, assurance_level=trusted.assurance_level,
    )
    wrong_provider = AuthenticatedPrincipal(
        issuer=trusted.issuer, subject=trusted.subject, provider_id="untrusted-provider",
        authenticated_at=trusted.authenticated_at, expires_at=trusted.expires_at,
        authentication_method=trusted.authentication_method, assurance_level=trusted.assurance_level,
    )
    assert policy(read, trusted) is True
    assert policy(mutation, trusted) is False
    assert policy(read, wrong_subject) is False
    assert policy(read, wrong_provider) is False


def test_authenticated_control_authorizer_rejects_stale_principal_and_invalid_age():
    import pytest
    from core.control.auth import ControlCommandPolicy

    base = _principal()
    stale = AuthenticatedPrincipal(
        issuer=base.issuer, subject=base.subject, provider_id=base.provider_id,
        authenticated_at=datetime.now(timezone.utc) - timedelta(minutes=6),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=1),
        authentication_method=base.authentication_method, assurance_level=base.assurance_level,
    )
    policy = ControlCommandPolicy(
        allowed_commands={"services.start"}, trusted_issuers={"issuer"},
        trusted_provider_ids={"provider"},
    )
    assert AuthenticatedControlAuthorizer(
        PrincipalProvider(stale), policy, max_authentication_age=timedelta(minutes=5),
    )(_command()) is False
    with pytest.raises(ValueError):
        AuthenticatedControlAuthorizer(
            PrincipalProvider(_principal()), policy, max_authentication_age=timedelta(0),
        )


def test_control_command_policy_snapshots_and_freezes_allowlists():
    from dataclasses import FrozenInstanceError
    import pytest
    from core.control.auth import ControlCommandPolicy

    commands = {"operations.get"}
    policy = ControlCommandPolicy(
        allowed_commands=commands,
        trusted_issuers={"issuer"},
        trusted_provider_ids={"provider"},
    )
    commands.add("operations.cancel")
    assert policy.allowed_commands == frozenset({"operations.get"})
    with pytest.raises(FrozenInstanceError):
        policy.allowed_commands = frozenset({"operations.cancel"})



def test_authenticated_control_authorizer_rejects_authentication_age_over_five_minutes():
    import pytest
    from core.control.auth import ControlCommandPolicy

    policy = ControlCommandPolicy(
        allowed_commands={"services.start"},
        trusted_issuers={"issuer"},
        trusted_provider_ids={"provider"},
    )
    with pytest.raises(ValueError, match="no longer than five minutes"):
        AuthenticatedControlAuthorizer(
            PrincipalProvider(_principal()),
            policy,
            max_authentication_age=timedelta(minutes=6),
        )



def test_authenticated_control_authorizer_freezes_trust_configuration():
    from dataclasses import FrozenInstanceError
    import pytest

    provider = PrincipalProvider(_principal())
    policy = lambda command, principal: True
    authorizer = AuthenticatedControlAuthorizer(provider, policy)

    with pytest.raises(FrozenInstanceError):
        authorizer.principal_provider = PrincipalProvider(_principal(subject="attacker"))
    with pytest.raises(FrozenInstanceError):
        authorizer.policy = lambda command, principal: True
    with pytest.raises(FrozenInstanceError):
        authorizer.max_authentication_age = timedelta(minutes=1)

    assert authorizer(_command()) is True


def test_control_command_policy_rejects_unicode_control_and_format_characters():
    import pytest
    from core.control.auth import ControlCommandPolicy

    for value in ("issuer\\x85alias", "provider\\u202e-id", "subject\\x9f"):
        with pytest.raises(ValueError, match="invalid value"):
            ControlCommandPolicy(
                allowed_commands={"operations.get"},
                trusted_issuers={value},
                trusted_provider_ids={"provider"},
            )


def test_authenticated_principal_rejects_unicode_controls_and_format_characters():
    import pytest
    from core.policies.authorization import AuthenticatedPrincipal, InvalidApproverError

    now = datetime.now(timezone.utc)
    for field, value in (
        ("issuer", "issuer\\x85name"),
        ("provider_id", "provider\\u202e-id"),
        ("authentication_method", "method\\u2066"),
        ("assurance_level", "level\\x9f"),
        ("subject", "operator\\u202e"),
    ):
        values = {
            "issuer": "issuer",
            "subject": "operator",
            "provider_id": "provider",
            "authenticated_at": now,
            "expires_at": now + timedelta(minutes=1),
            "authentication_method": "test",
            "assurance_level": "test",
        }
        values[field] = value
        with pytest.raises(InvalidApproverError):
            AuthenticatedPrincipal(**values)


def test_control_command_rejects_unicode_controls_in_actor():
    import pytest

    for actor in ("operator\\x85", "operator\\u202e"):
        with pytest.raises(ValueError, match="actor"):
            _command(actor=actor)
