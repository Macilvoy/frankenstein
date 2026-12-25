"""OIDC ID-token verification for authenticated orchestration principals.

Trust configuration and token acquisition are injected by the application. Tokens
are never returned, persisted, or included in diagnostics by this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Protocol
from urllib.parse import urlparse

import jwt
from jwt import PyJWKClient

from core.policies.authorization import (
    AuthenticatedPrincipal,
    AuthenticatedPrincipalProvider,
)


class OidcAuthenticationError(RuntimeError):
    """An identity assertion could not be verified safely."""


class CurrentIdentityTokenSource(Protocol):
    """Returns the ID token bound to the current trusted application session."""

    def get_current_id_token(self) -> str:
        ...


class OidcSessionValidator(Protocol):
    """Checks provider-side session/revocation state for a verified token."""

    def validate_session(
        self,
        *,
        issuer: str,
        subject: str,
        token_id: str,
        issued_at: datetime,
        expires_at: datetime,
    ) -> bool:
        ...


@dataclass(frozen=True, slots=True)
class OidcIdentityConfig:
    issuer: str
    audience: str
    jwks_uri: str
    provider_id: str
    maximum_authentication_age_seconds: int = 300
    clock_skew_seconds: int = 30
    jwks_timeout_seconds: int = 5

    def __post_init__(self) -> None:
        for field_name in ("issuer", "audience", "jwks_uri", "provider_id"):
            value = getattr(self, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string.")
        for field_name in ("issuer", "jwks_uri"):
            parsed = urlparse(getattr(self, field_name))
            if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
                raise ValueError(f"{field_name} must be an absolute HTTPS URL.")
        if self.issuer.endswith("/"):
            raise ValueError("issuer must use its exact configured form without a trailing slash.")
        if not 1 <= self.maximum_authentication_age_seconds <= 3600:
            raise ValueError("maximum_authentication_age_seconds must be 1..3600.")
        if not 0 <= self.clock_skew_seconds <= 120:
            raise ValueError("clock_skew_seconds must be 0..120.")
        if not 1 <= self.jwks_timeout_seconds <= 30:
            raise ValueError("jwks_timeout_seconds must be 1..30.")


class OidcAuthenticatedPrincipalProvider(AuthenticatedPrincipalProvider):
    """Verify a current OIDC ID token and expose only bounded principal data.

    The issuer, audience, and JWKS URL are deployment-owned configuration.
    The token source must be bound to the current authenticated application
    session. Session validation is mandatory and fails closed.
    """

    def __init__(
        self,
        config: OidcIdentityConfig,
        *,
        token_source: CurrentIdentityTokenSource,
        session_validator: OidcSessionValidator,
        jwks_client: PyJWKClient | None = None,
        clock=None,
    ) -> None:
        if not callable(getattr(token_source, "get_current_id_token", None)):
            raise TypeError("token_source must provide get_current_id_token().")
        if not callable(getattr(session_validator, "validate_session", None)):
            raise TypeError("session_validator must provide validate_session().")
        self.config = config
        self._token_source = token_source
        self._session_validator = session_validator
        self._jwks_client = jwks_client or PyJWKClient(
            config.jwks_uri,
            cache_keys=True,
            timeout=config.jwks_timeout_seconds,
        )
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    def resolve_current_principal(self) -> AuthenticatedPrincipal:
        try:
            token = self._token_source.get_current_id_token()
            if not isinstance(token, str) or not token or len(token) > 65536:
                raise OidcAuthenticationError("Current identity token is missing or invalid.")

            signing_key = self._jwks_client.get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256", "RS384", "RS512", "ES256", "ES384", "ES512"],
                issuer=self.config.issuer,
                audience=self.config.audience,
                leeway=self.config.clock_skew_seconds,
                options={
                    "require": ["exp", "iat", "iss", "sub", "aud", "jti", "auth_time"],
                    "verify_signature": True,
                    "verify_exp": False,
                    "verify_iat": False,
                    "verify_nbf": False,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
            header = jwt.get_unverified_header(token)
            algorithm = header.get("alg")
            if algorithm not in {"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"}:
                raise OidcAuthenticationError("Identity token algorithm is not permitted.")
            if header.get("kid") is None:
                raise OidcAuthenticationError("Identity token has no signing key identifier.")

            audiences = claims["aud"] if isinstance(claims["aud"], list) else [claims["aud"]]
            if len(audiences) > 1 and claims.get("azp") != self.config.audience:
                raise OidcAuthenticationError("Identity token authorized party does not match.")
            if claims.get("azp") is not None and claims["azp"] != self.config.audience:
                raise OidcAuthenticationError("Identity token authorized party does not match.")

            now = self._clock()
            if not isinstance(now, datetime) or now.tzinfo is None:
                raise OidcAuthenticationError("Identity verifier clock is invalid.")
            now = now.astimezone(timezone.utc)
            auth_time = _claim_datetime(claims["auth_time"])
            issued_at = _claim_datetime(claims["iat"])
            expires_at = _claim_datetime(claims["exp"])
            not_before = (
                _claim_datetime(claims["nbf"])
                if "nbf" in claims
                else None
            )
            allowed_future = _seconds(self.config.clock_skew_seconds)
            if issued_at > now + allowed_future:
                raise OidcAuthenticationError("Identity token issued-at time is in the future.")
            if not_before is not None and not_before > now + allowed_future:
                raise OidcAuthenticationError("Identity token is not yet valid.")
            if auth_time > now + allowed_future:
                raise OidcAuthenticationError("Identity authentication time is in the future.")
            if (now - auth_time).total_seconds() > self.config.maximum_authentication_age_seconds:
                raise OidcAuthenticationError("Identity authentication is stale.")
            # Expiry is a hard authorization boundary: clock skew may tolerate
            # slightly future-issued/not-before claims, but never extends a
            # token's lifetime beyond its signed exp timestamp.
            if expires_at <= now:
                raise OidcAuthenticationError("Identity token has expired.")

            issuer = claims["iss"]
            subject = claims["sub"]
            token_id = claims["jti"]
            if not all(isinstance(v, str) and v.strip() for v in (issuer, subject, token_id)):
                raise OidcAuthenticationError("Identity token subject or token identifier is invalid.")
            methods = claims.get("amr", [])
            if not isinstance(methods, list) or not methods or any(
                not isinstance(item, str) or not item or len(item) > 64 for item in methods
            ):
                raise OidcAuthenticationError("Identity authentication-method claim is missing or invalid.")
            assurance = claims.get("acr")
            if not isinstance(assurance, str) or not assurance.strip() or len(assurance) > 256:
                raise OidcAuthenticationError("Identity assurance claim is missing or invalid.")

            # Do not query revocation/session state until every local claim
            # invariant has passed. Invalid tokens must have no session-side
            # effects and must not disclose whether a session exists.
            if not self._session_validator.validate_session(
                issuer=issuer,
                subject=subject,
                token_id=token_id,
                issued_at=issued_at,
                expires_at=expires_at,
            ):
                raise OidcAuthenticationError("Identity session is inactive or revoked.")

            return AuthenticatedPrincipal(
                issuer=issuer,
                subject=subject,
                provider_id=self.config.provider_id,
                authenticated_at=auth_time,
                expires_at=expires_at,
                authentication_method="+".join(sorted(set(methods))),
                assurance_level=assurance,
            )
        except OidcAuthenticationError:
            raise
        except Exception as exc:
            # Do not include provider/token/library exception messages: they may
            # contain URLs, response bodies, or token fragments.
            raise OidcAuthenticationError(
                f"OIDC identity verification failed ({type(exc).__name__})."
            ) from None


def _claim_datetime(value) -> datetime:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise OidcAuthenticationError("Identity token timestamp claim is invalid.")
    return datetime.fromtimestamp(value, tz=timezone.utc)


def _seconds(value: int):
    from datetime import timedelta

    return timedelta(seconds=value)
