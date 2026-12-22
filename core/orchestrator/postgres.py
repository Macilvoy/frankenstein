"""Secure PostgreSQL connection factory for orchestration."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from core.credentials.authorization import CredentialAuthorizationRequest
from core.credentials.leases import CredentialLease
from core.credentials.providers import CredentialValue
from core.credentials.resolver import CredentialResolver
from core.orchestrator.database import DatabaseSettings


class PostgresConnectionError(RuntimeError):
    """Safe error raised when an authorized database connection fails."""

    def __init__(
        self,
        message: str,
        *,
        stage: str | None = None,
        cause_type: str | None = None,
        sqlstate: str | None = None,
    ) -> None:
        super().__init__(message)
        self.stage = stage
        self.cause_type = cause_type
        self.sqlstate = sqlstate


RequestFactory = Callable[
    [DatabaseSettings, str],
    CredentialAuthorizationRequest,
]

LeaseFactory = Callable[
    [CredentialAuthorizationRequest],
    CredentialLease,
]

ConnectFunction = Callable[..., Any]


@dataclass(frozen=True, slots=True)
class PostgresCredentialConnectionFactory:
    """Resolve an authorized connection credential and open PostgreSQL.

    The request factory must create a trusted authorization request.
    It is responsible for supplying the real execution, role, harness,
    requester and operation identities.

    Scope permissions are supplied separately by trusted application
    composition. No implicit scope or authorization fallback exists.

    The optional lease factory supports lifecycle-managed credentials.
    Its leases are closed immediately after connection establishment.
    """

    credential_resolver: CredentialResolver
    request_factory: RequestFactory = field(repr=False, compare=False)
    allowed_scopes: tuple[str, ...] = ("user-global",)
    lease_factory: LeaseFactory | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    connect_function: ConnectFunction | None = field(
        default=None,
        repr=False,
        compare=False,
    )

    def __post_init__(self) -> None:
        if not isinstance(self.credential_resolver, CredentialResolver):
            raise TypeError("A valid CredentialResolver is required.")

        if not callable(self.request_factory):
            raise TypeError("A trusted request factory is required.")

        if not isinstance(self.allowed_scopes, tuple) or not self.allowed_scopes:
            raise ValueError("Explicit credential scopes are required.")

        if any(
            not isinstance(scope, str) or not scope.strip()
            for scope in self.allowed_scopes
        ):
            raise ValueError("Invalid credential scope permission.")

        if len(set(self.allowed_scopes)) != len(self.allowed_scopes):
            raise ValueError("Duplicate credential scope permission.")

        if self.lease_factory is not None and not callable(self.lease_factory):
            raise TypeError("Invalid credential lease factory.")

        if (
            self.connect_function is not None
            and not callable(self.connect_function)
        ):
            raise TypeError("Invalid PostgreSQL connect function.")

        if (
            self.credential_resolver.lifecycle_storages
            and self.lease_factory is None
        ):
            raise ValueError(
                "Lifecycle-managed credentials require an execution lease."
            )

    def __call__(
        self,
        settings: DatabaseSettings,
        *,
        purpose: str,
    ) -> Any:
        if not isinstance(settings, DatabaseSettings):
            raise PostgresConnectionError("Invalid database settings.")

        if not isinstance(purpose, str) or not purpose.strip():
            raise PostgresConnectionError("Invalid connection purpose.")

        lease = None
        connection = None
        stage = "request_factory"

        try:
            request = self.request_factory(settings, purpose)

            if not isinstance(request, CredentialAuthorizationRequest):
                raise PostgresConnectionError(
                    "The authorization request is invalid."
                )

            if request.credential_id != settings.connection_profile:
                raise PostgresConnectionError(
                    "The authorized credential does not match the database profile."
                )

            if request.operation != purpose:
                raise PostgresConnectionError(
                    "The authorization operation does not match the connection purpose."
                )

            if self.lease_factory is not None:
                stage = "lease_factory"
                lease = self.lease_factory(request)

                if not isinstance(lease, CredentialLease):
                    raise PostgresConnectionError(
                        "The credential lease is invalid."
                    )

                if (
                    lease.execution_id != request.execution_id
                    or lease.harness_id != request.harness
                    or settings.connection_profile
                    not in lease.allowed_credential_ids
                ):
                    raise PostgresConnectionError(
                        "The credential lease does not match the request."
                    )

            stage = "credential_resolution"
            credential = self.credential_resolver.resolve(
                request,
                allowed_scopes=self.allowed_scopes,
                lease=lease,
            )

            if lease is not None:
                credential = lease.get(
                    settings.connection_profile,
                    execution_id=request.execution_id,
                    harness_id=request.harness,
                )

            if not isinstance(credential, CredentialValue):
                raise PostgresConnectionError(
                    "Credential resolution returned an invalid value."
                )

            stage = "credential_reveal"
            conninfo = credential.reveal()

            stage = "driver_load"
            connect = self.connect_function
            if connect is None:
                try:
                    import psycopg
                except Exception:
                    raise PostgresConnectionError(
                        "The PostgreSQL driver is unavailable. "
                        "Install the optional psycopg dependency."
                    ) from None

                connect = psycopg.connect

            stage = "postgres_connect"
            try:
                connection = connect(
                    conninfo,
                    connect_timeout=settings.connect_timeout_seconds,
                    application_name=settings.application_name,
                )
            except Exception as exc:
                # SQLSTATE and exception class are diagnostic metadata; never
                # include driver text, which may contain endpoint or auth data.
                raw_sqlstate = getattr(exc, "sqlstate", None)
                sqlstate = (
                    raw_sqlstate
                    if isinstance(raw_sqlstate, str)
                    and len(raw_sqlstate) == 5
                    and raw_sqlstate.isalnum()
                    else None
                )
                details = f"cause={type(exc).__name__}"
                if sqlstate is not None:
                    details += f", sqlstate={sqlstate}"
                raise PostgresConnectionError(
                    "PostgreSQL connection failed "
                    f"({details}). Check connectivity and authorized credentials.",
                    stage="postgres_connect",
                    cause_type=type(exc).__name__,
                    sqlstate=sqlstate,
                ) from None

            if connection is None:
                raise PostgresConnectionError(
                    "The PostgreSQL driver returned no connection."
                )

            return connection

        except PostgresConnectionError:
            raise
        except Exception as exc:
            # Report only a fixed stage and exception class. Never include
            # exception text, connection info, credential values, or headers.
            raise PostgresConnectionError(
                "Authorized PostgreSQL connection setup failed "
                f"(stage={stage}, cause={type(exc).__name__}).",
                stage=stage,
                cause_type=type(exc).__name__,
            ) from None
        finally:
            if lease is not None:
                try:
                    lease.close()
                except Exception:
                    if connection is not None:
                        try:
                            connection.close()
                        except Exception:
                            pass
                    raise PostgresConnectionError(
                        "Credential lease cleanup failed."
                    ) from None
