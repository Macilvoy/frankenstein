from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from core.identity.oidc import (
    OidcAuthenticatedPrincipalProvider,
    OidcAuthenticationError,
    OidcIdentityConfig,
)


ISSUER = "https://identity.example.test"
AUDIENCE = "frankenstein"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)


class TokenSource:
    def __init__(self, token):
        self.token = token

    def get_current_id_token(self):
        return self.token


class SessionValidator:
    def __init__(self, active=True):
        self.active = active
        self.calls = []

    def validate_session(self, **kwargs):
        self.calls.append(kwargs)
        return self.active


class FakeJwks:
    def __init__(self, key):
        self.key = key
        self.calls = []

    def get_signing_key_from_jwt(self, token):
        self.calls.append(token)
        return SimpleNamespace(key=self.key)


@pytest.fixture
def identity_setup():
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_key = private_key.public_key()
    config = OidcIdentityConfig(
        issuer=ISSUER,
        audience=AUDIENCE,
        jwks_uri="https://identity.example.test/.well-known/jwks.json",
        provider_id="example-oidc",
    )

    def issue(**overrides):
        claims = {
            "iss": ISSUER,
            "sub": "human-reviewer-42",
            "aud": AUDIENCE,
            "iat": int((NOW - timedelta(seconds=10)).timestamp()),
            "auth_time": int((NOW - timedelta(seconds=10)).timestamp()),
            "exp": int((NOW + timedelta(minutes=5)).timestamp()),
            "jti": "token-unique-1",
            "amr": ["pwd", "mfa"],
            "acr": "urn:example:loa:2",
        }
        claims.update(overrides)
        return jwt.encode(
            claims,
            private_key,
            algorithm="RS256",
            headers={"kid": "test-key"},
        )

    def provider(token, *, active=True):
        sessions = SessionValidator(active=active)
        jwks = FakeJwks(public_key)
        instance = OidcAuthenticatedPrincipalProvider(
            config,
            token_source=TokenSource(token),
            session_validator=sessions,
            jwks_client=jwks,
            clock=lambda: NOW,
        )
        return instance, sessions, jwks

    return issue, provider


def test_oidc_provider_returns_only_verified_principal(identity_setup):
    issue, provider = identity_setup
    instance, sessions, jwks = provider(issue())

    principal = instance.resolve_current_principal()

    assert principal.issuer == ISSUER
    assert principal.subject == "human-reviewer-42"
    assert principal.provider_id == "example-oidc"
    assert principal.authentication_method == "mfa+pwd"
    assert principal.assurance_level == "urn:example:loa:2"
    assert principal.authenticated_at == NOW - timedelta(seconds=10)
    assert len(sessions.calls) == 1
    assert sessions.calls[0]["token_id"] == "token-unique-1"
    assert len(jwks.calls) == 1
    assert "token" not in principal.to_audit_payload()


@pytest.mark.parametrize(
    "overrides",
    [
        {"iss": "https://attacker.example"},
        {"aud": "other-application"},
        {"sub": ""},
        {"exp": int((NOW - timedelta(seconds=1)).timestamp())},
        {"auth_time": int((NOW - timedelta(minutes=10)).timestamp())},
        {"iat": int((NOW + timedelta(minutes=2)).timestamp())},
        {"nbf": int((NOW + timedelta(minutes=2)).timestamp())},
        {"amr": []},
        {"acr": ""},
        {"jti": ""},
    ],
)
def test_oidc_provider_rejects_invalid_or_stale_claims(identity_setup, overrides):
    issue, provider = identity_setup
    instance, sessions, _ = provider(issue(**overrides))

    with pytest.raises(OidcAuthenticationError):
        instance.resolve_current_principal()

    assert sessions.calls == []


def test_oidc_provider_fails_closed_when_session_is_revoked(identity_setup):
    issue, provider = identity_setup
    instance, sessions, _ = provider(issue(), active=False)

    with pytest.raises(OidcAuthenticationError, match="inactive or revoked"):
        instance.resolve_current_principal()

    assert len(sessions.calls) == 1


def test_oidc_provider_rejects_missing_token(identity_setup):
    _, provider = identity_setup
    instance, sessions, _ = provider("")

    with pytest.raises(OidcAuthenticationError, match="missing or invalid"):
        instance.resolve_current_principal()

    assert sessions.calls == []


def test_oidc_config_requires_https_trust_endpoints():
    with pytest.raises(ValueError, match="HTTPS"):
        OidcIdentityConfig(
            issuer="http://identity.example.test",
            audience=AUDIENCE,
            jwks_uri="https://identity.example.test/jwks",
            provider_id="example-oidc",
        )


def test_oidc_provider_rejects_multi_audience_without_matching_azp(identity_setup):
    issue, provider = identity_setup
    instance, sessions, _ = provider(
        issue(aud=[AUDIENCE, "another-client"], azp="another-client")
    )

    with pytest.raises(OidcAuthenticationError, match="authorized party"):
        instance.resolve_current_principal()

    assert sessions.calls == []
