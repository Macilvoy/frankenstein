from __future__ import annotations

import os
import secrets
import shutil
import subprocess
import tempfile

from dataclasses import dataclass
from pathlib import Path

import keyring


ADMIN_USERNAME = "frankenstein_admin"
ADMIN_KEYRING_SERVICE = "Frankenstein PostgreSQL"
ADMIN_KEYRING_ACCOUNT = "postgresql-admin"


class PostgreSQLClusterError(RuntimeError):
    pass


@dataclass(frozen=True)
class PostgreSQLClusterResult:
    data_path: str
    administrator: str
    initialized: bool
    credential_stored: bool


def _run_checked(arguments: list[str], timeout: int = 180) -> str:
    try:
        result = subprocess.run(
            arguments,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PostgreSQLClusterError(
            "PostgreSQL cluster initialization command failed to run."
        ) from exc

    if result.returncode != 0:
        # Do not propagate process output: it may contain sensitive details.
        raise PostgreSQLClusterError(
            "PostgreSQL cluster initialization failed. "
            f"Exit code: {result.returncode}."
        )

    return result.stdout


def _windows_keyring():
    if os.name != "nt":
        raise PostgreSQLClusterError(
            "This cluster bootstrap currently requires Windows."
        )

    backend = keyring.get_keyring()
    backend_module = type(backend).__module__

    if not backend_module.startswith("keyring.backends.Windows"):
        raise PostgreSQLClusterError(
            "The active keyring backend is not Windows Credential Manager. "
            "Refusing to store the PostgreSQL administrator secret."
        )

    return backend


def _protect_password_file(path: Path) -> None:
    try:
        identity = subprocess.run(
            ["whoami.exe"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout.strip()

        if not identity:
            raise RuntimeError("Windows identity could not be determined.")

        subprocess.run(
            [
                "icacls.exe",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{identity}:(F)",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        result = subprocess.run(
            ["icacls.exe", str(path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

        if identity.lower() not in result.stdout.lower():
            raise RuntimeError("Password-file ACL verification failed.")

    except Exception as exc:
        raise PostgreSQLClusterError(
            "Unable to secure the temporary PostgreSQL password file."
        ) from exc


def initialize_postgresql_cluster(
    installation_root: Path,
    data_path: Path,
) -> PostgreSQLClusterResult:
    """Initialize a new local cluster and store its admin password securely.

    Does not start PostgreSQL, register a Windows service, or create the
    application database/role.
    """
    if os.name != "nt":
        raise PostgreSQLClusterError(
            "Managed PostgreSQL cluster initialization currently supports Windows only."
        )

    installation_root = Path(installation_root).expanduser().resolve()
    data_path = Path(data_path).expanduser().resolve()

    initdb = installation_root / "bin" / "initdb.exe"

    if not initdb.is_file():
        raise FileNotFoundError(initdb)

    if data_path.exists():
        raise FileExistsError(
            "Refusing to initialize over an existing PostgreSQL data directory."
        )

    if not data_path.parent.is_dir():
        data_path.parent.mkdir(parents=True, exist_ok=True)

    backend = _windows_keyring()
    password = secrets.token_urlsafe(48)
    credential_written = False
    password_file = None
    initialized = False

    fd, name = tempfile.mkstemp(
        prefix=".frankenstein-postgres-",
        suffix=".pwd",
        dir=data_path.parent,
    )
    password_file = Path(name)

    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(password + "\n")

        _protect_password_file(password_file)

        keyring.set_password(
            ADMIN_KEYRING_SERVICE,
            ADMIN_KEYRING_ACCOUNT,
            password,
        )
        credential_written = True

        stored = keyring.get_password(
            ADMIN_KEYRING_SERVICE,
            ADMIN_KEYRING_ACCOUNT,
        )
        if stored != password:
            raise PostgreSQLClusterError(
                "Administrator credential could not be verified in Windows Credential Manager."
            )

        _run_checked(
            [
                str(initdb),
                f"--pgdata={data_path}",
                f"--username={ADMIN_USERNAME}",
                f"--pwfile={password_file}",
                "--auth-local=scram-sha-256",
                "--auth-host=scram-sha-256",
                "--encoding=UTF8",
                "--data-checksums",
                "--no-instructions",
            ],
            timeout=300,
        )

        initialized = True

        required = (
            data_path / "PG_VERSION",
            data_path / "postgresql.conf",
            data_path / "pg_hba.conf",
        )
        if not all(path.is_file() for path in required):
            raise PostgreSQLClusterError(
                "Initialized cluster is missing required configuration files."
            )

        version = (data_path / "PG_VERSION").read_text(
            encoding="ascii"
        ).strip()
        if version != "18":
            raise PostgreSQLClusterError(
                "Initialized cluster has an unexpected PostgreSQL major version."
            )

        return PostgreSQLClusterResult(
            data_path=str(data_path),
            administrator=ADMIN_USERNAME,
            initialized=True,
            credential_stored=True,
        )

    except Exception:
        if initialized or data_path.exists():
            shutil.rmtree(data_path, ignore_errors=True)

        if credential_written:
            try:
                keyring.delete_password(
                    ADMIN_KEYRING_SERVICE,
                    ADMIN_KEYRING_ACCOUNT,
                )
            except Exception:
                pass

        raise

    finally:
        if password_file is not None:
            password_file.unlink(missing_ok=True)

        password = ""
