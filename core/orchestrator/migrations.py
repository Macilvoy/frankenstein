"""Versioned PostgreSQL migration runner."""

from __future__ import annotations

import re
from pathlib import Path

from core.orchestrator.database import DatabaseRuntime


class MigrationError(RuntimeError):
    """A migration could not be applied safely."""


_LOCK_ID = 731904215


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(
        r"[a-z_][a-z0-9_]{0,62}", value
    ):
        raise MigrationError("Invalid PostgreSQL schema identifier.")
    return '"' + value + '"'


def _migration_files(directory: Path) -> list[tuple[int, str, Path]]:
    found = []
    for path in directory.glob("[0-9][0-9][0-9]_*.sql"):
        match = re.match(r"^([0-9]{3})_(.+)\.sql$", path.name)
        if match:
            found.append((int(match.group(1)), match.group(2), path))
    found.sort(key=lambda item: item[0])
    versions = [item[0] for item in found]
    if len(versions) != len(set(versions)):
        raise MigrationError("Duplicate migration version.")
    return found


def _split_sql_statements(sql: str) -> list[str]:
    """Split ordinary DDL statements without treating comment text as SQL.

    Migration files intentionally avoid procedural blocks and embedded
    semicolons. Strip full-line SQL comments before splitting so punctuation
    in documentation comments cannot become executable statements.
    """
    uncommented = re.sub(r"(?m)^\\s*--[^\\r\\n]*(?:\\r?\\n|$)", "", sql)
    return [
        statement.strip()
        for statement in uncommented.split(";")
        if statement.strip()
    ]


def apply_migrations(
    database: DatabaseRuntime,
    *,
    directory: str | Path | None = None,
) -> tuple[int, ...]:
    """Apply unapplied migrations, each in its own transaction.

    Requires a psycopg-compatible connection. The connection factory must
    return a connection with transaction context-manager support.
    """
    schema = _identifier(database.settings.schema)
    migration_dir = (
        Path(directory)
        if directory is not None
        else Path(__file__).resolve().parent / "migrations"
    )
    migrations = _migration_files(migration_dir)
    applied_now: list[int] = []

    with database.connect(purpose="orchestration.migrations") as connection:
        # Keep the session-level advisory lock outside migration transactions.
        # This allows each connection.transaction() below to be an independent
        # top-level transaction instead of a nested savepoint.
        connection.autocommit = True

        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_lock(%s)", (_LOCK_ID,))
        try:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
                    cursor.execute(
                        f"""
                        CREATE TABLE IF NOT EXISTS {schema}.frank_schema_migrations (
                            version INTEGER PRIMARY KEY,
                            name TEXT NOT NULL,
                            checksum TEXT NOT NULL,
                            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )
                        """
                    )

            for version, name, path in migrations:
                raw_sql = path.read_text(encoding="utf-8")
                if "{{schema}}" not in raw_sql:
                    raise MigrationError(
                        f"Migration {path.name} has no schema placeholder."
                    )
                sql = raw_sql.replace("{{schema}}", schema)

                import hashlib
                checksum = hashlib.sha256(raw_sql.encode("utf-8")).hexdigest()

                with connection.transaction():
                    with connection.cursor() as cursor:
                        cursor.execute(
                            f"""
                            SELECT checksum
                            FROM {schema}.frank_schema_migrations
                            WHERE version = %s
                            """,
                            (version,),
                        )
                        existing = cursor.fetchone()
                        if existing is not None:
                            if existing[0] != checksum:
                                raise MigrationError(
                                    f"Applied migration {version} was modified."
                                )
                            continue

                        # These migrations contain ordinary DDL statements only;
                        # no procedural blocks or embedded semicolons.
                        statements = _split_sql_statements(sql)
                        for statement in statements:
                            cursor.execute(statement)

                        cursor.execute(
                            f"""
                            INSERT INTO {schema}.frank_schema_migrations
                                (version, name, checksum)
                            VALUES (%s, %s, %s)
                            """,
                            (version, name, checksum),
                        )
                applied_now.append(version)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", (_LOCK_ID,))

    return tuple(applied_now)
