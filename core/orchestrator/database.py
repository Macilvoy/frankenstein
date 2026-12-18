"""Database configuration and connection boundary for orchestration.

Connection secrets are deliberately resolved outside this module.
The application supplies a connection factory backed by its credential
resolution and authorization services.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol

from core.config.loader import ConfigError, load_config


class DatabaseConfigurationError(ValueError):
    """Invalid orchestration database configuration."""


@dataclass(frozen=True, slots=True)
class DatabaseSettings:
    backend: str
    schema: str
    connection_profile: str
    connect_timeout_seconds: int = 10
    application_name: str = "frankenstein"
    pool_min_size: int = 1
    pool_max_size: int = 5
    pool_timeout_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.backend != "postgresql":
            raise DatabaseConfigurationError(
                "Only PostgreSQL is currently supported."
            )
        if not self.schema or not self.schema.replace("_", "a").isalnum():
            raise DatabaseConfigurationError("Invalid database schema.")
        if not self.connection_profile:
            raise DatabaseConfigurationError(
                "A database connection profile is required."
            )
        if self.connect_timeout_seconds < 1:
            raise DatabaseConfigurationError("Invalid connection timeout.")
        if self.pool_min_size < 1 or self.pool_max_size < self.pool_min_size:
            raise DatabaseConfigurationError("Invalid connection pool limits.")
        if self.pool_timeout_seconds <= 0:
            raise DatabaseConfigurationError("Invalid pool timeout.")


def database_settings_from_data(data: dict[str, Any]) -> DatabaseSettings:
    """Validate and construct immutable database settings."""
    from core.config.loader import validate_config

    try:
        validate_config(data, "orchestration-database")
        pool = data.get("pool", {})
        return DatabaseSettings(
            backend=data["backend"],
            schema=data["schema"],
            connection_profile=data["connection_profile"],
            connect_timeout_seconds=data.get("connect_timeout_seconds", 10),
            application_name=data.get("application_name", "frankenstein"),
            pool_min_size=pool.get("min_size", 1),
            pool_max_size=pool.get("max_size", 5),
            pool_timeout_seconds=pool.get("timeout_seconds", 10.0),
        )
    except (ConfigError, KeyError, TypeError, ValueError) as exc:
        raise DatabaseConfigurationError(
            f"Invalid orchestration database configuration: {exc}"
        ) from exc


def load_database_settings(path: str | Path) -> DatabaseSettings:
    try:
        data = load_config(path, "orchestration-database")
    except ConfigError as exc:
        raise DatabaseConfigurationError(str(exc)) from exc
    return database_settings_from_data(data)


class ConnectionFactory(Protocol):
    """Create a database connection using an authorized secret resolver."""

    def __call__(
        self,
        settings: DatabaseSettings,
        *,
        purpose: str,
    ) -> Any:
        """Return a connection or raise a safe connection error."""


@dataclass(frozen=True, slots=True)
class DatabaseRuntime:
    """Non-owning database configuration and connection factory."""

    settings: DatabaseSettings
    connection_factory: ConnectionFactory

    def connect(self, *, purpose: str = "orchestration") -> Any:
        if not purpose or not isinstance(purpose, str):
            raise ValueError("A connection purpose is required.")
        return self.connection_factory(self.settings, purpose=purpose)
