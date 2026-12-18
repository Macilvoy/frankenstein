from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request
import zipfile

from dataclasses import dataclass
from pathlib import Path, PurePosixPath


@dataclass(frozen=True)
class PostgreSQLDistribution:
    version: str
    revision: str
    platform: str
    architecture: str
    archive_url: str
    checksum_url: str
    publisher: str = "EnterpriseDB Corporation"

    @property
    def filename(self) -> str:
        return (
            f"postgresql-{self.version}-{self.revision}-"
            f"{self.platform}-{self.architecture}-binaries.zip"
        )


POSTGRESQL_WINDOWS_X64 = PostgreSQLDistribution(
    version="18.7",
    revision="1",
    platform="windows",
    architecture="x64",
    archive_url=(
        "https://get.enterprisedb.com/postgresql/"
        "postgresql-18.7-1-windows-x64-binaries.zip"
    ),
    checksum_url=(
        "https://get.enterprisedb.com/postgresql/"
        "postgresql-18.7-1-windows-x64-binaries.zip.sha256"
    ),
)


class PostgreSQLDistributionError(RuntimeError):
    pass


def read_publisher_checksum(
    distribution: PostgreSQLDistribution,
    timeout: int = 30,
) -> str:
    request = urllib.request.Request(
        distribution.checksum_url,
        headers={"User-Agent": "Frankenstein-Environment-Manager"},
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.geturl().split(":")[0].lower() != "https":
                raise PostgreSQLDistributionError(
                    "Checksum source did not remain on HTTPS."
                )
            content = response.read(4096).decode("ascii", errors="strict")
    except Exception as exc:
        raise PostgreSQLDistributionError(
            "Unable to retrieve the publisher checksum."
        ) from exc

    match = re.search(r"(?i)\b([0-9a-f]{64})\b", content)
    if not match:
        raise PostgreSQLDistributionError(
            "Publisher checksum response was not a valid SHA-256 value."
        )

    return match.group(1).lower()


def calculate_sha256(path: Path) -> str:
    digest = hashlib.sha256()

    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)

    return digest.hexdigest()


def download_verified_archive(
    distribution: PostgreSQLDistribution,
    destination: Path,
    timeout: int = 60,
) -> Path:
    """Download only after retrieving the publisher checksum.

    The archive is retained only after its SHA-256 matches.
    """
    destination = Path(destination).expanduser().resolve()
    destination.mkdir(parents=True, exist_ok=True)

    expected = read_publisher_checksum(distribution)
    archive = destination / distribution.filename

    fd, temporary_name = tempfile.mkstemp(
        prefix=".postgres-download-",
        suffix=".zip",
        dir=destination,
    )
    os.close(fd)
    temporary = Path(temporary_name)

    try:
        request = urllib.request.Request(
            distribution.archive_url,
            headers={"User-Agent": "Frankenstein-Environment-Manager"},
        )

        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.geturl().split(":")[0].lower() != "https":
                raise PostgreSQLDistributionError(
                    "Archive download did not remain on HTTPS."
                )

            with temporary.open("wb") as output:
                shutil.copyfileobj(response, output, length=1024 * 1024)

        actual = calculate_sha256(temporary)

        if actual != expected:
            raise PostgreSQLDistributionError(
                "PostgreSQL archive SHA-256 verification failed."
            )

        temporary.replace(archive)
        return archive

    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def verify_archive(
    archive: Path,
    distribution: PostgreSQLDistribution,
) -> str:
    archive = Path(archive).expanduser().resolve()

    if not archive.is_file():
        raise FileNotFoundError(archive)

    expected = read_publisher_checksum(distribution)
    actual = calculate_sha256(archive)

    if actual != expected:
        raise PostgreSQLDistributionError(
            "Archive does not match the publisher checksum."
        )

    return actual


def _safe_member_path(name: str) -> PurePosixPath:
    path = PurePosixPath(name)

    if path.is_absolute() or ".." in path.parts:
        raise PostgreSQLDistributionError(
            "Archive contains an unsafe path."
        )

    if path.parts and ":" in path.parts[0]:
        raise PostgreSQLDistributionError(
            "Archive contains a drive-qualified path."
        )

    return path


def inspect_archive(archive: Path) -> tuple[str, ...]:
    """Validate ZIP structure before extracting any member."""
    archive = Path(archive).resolve()

    try:
        with zipfile.ZipFile(archive) as bundle:
            members = bundle.infolist()

            if not members:
                raise PostgreSQLDistributionError(
                    "PostgreSQL archive is empty."
                )

            total_size = 0
            names = []

            for member in members:
                path = _safe_member_path(member.filename)
                total_size += member.file_size

                if total_size > 2 * 1024 * 1024 * 1024:
                    raise PostgreSQLDistributionError(
                        "Archive exceeds the extraction size limit."
                    )

                if member.flag_bits & 0x1:
                    raise PostgreSQLDistributionError(
                        "Encrypted archive members are not supported."
                    )

                names.append(str(path))

            required = {
                "pgsql/bin/postgres.exe",
                "pgsql/bin/initdb.exe",
                "pgsql/bin/pg_ctl.exe",
            }

            if not required.issubset(set(names)):
                raise PostgreSQLDistributionError(
                    "Archive is missing required PostgreSQL server binaries."
                )

            return tuple(names)

    except zipfile.BadZipFile as exc:
        raise PostgreSQLDistributionError(
            "Downloaded archive is not a valid ZIP file."
        ) from exc


def extract_verified_archive(
    archive: Path,
    destination: Path,
    distribution: PostgreSQLDistribution,
) -> Path:
    """Verify checksum and ZIP paths before extraction.

    Extraction occurs in a fresh sibling staging directory.
    Existing destination directories are never overwritten.
    """
    archive = Path(archive).expanduser().resolve()
    destination = Path(destination).expanduser().resolve()

    if destination.exists():
        raise FileExistsError(
            "Refusing to overwrite an existing PostgreSQL directory."
        )

    verify_archive(archive, distribution)
    inspect_archive(archive)

    destination.parent.mkdir(parents=True, exist_ok=True)

    staging = Path(
        tempfile.mkdtemp(
            prefix=".postgres-extract-",
            dir=destination.parent,
        )
    )

    try:
        with zipfile.ZipFile(archive) as bundle:
            for member in bundle.infolist():
                relative = _safe_member_path(member.filename)
                target = staging.joinpath(*relative.parts)

                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)

                with bundle.open(member) as source:
                    with target.open("xb") as output:
                        shutil.copyfileobj(source, output)

        root = staging / "pgsql"
        required = (
            root / "bin" / "postgres.exe",
            root / "bin" / "initdb.exe",
            root / "bin" / "pg_ctl.exe",
        )

        if not all(path.is_file() for path in required):
            raise PostgreSQLDistributionError(
                "Extracted PostgreSQL binaries failed verification."
            )

        root.replace(destination)

        return destination

    except Exception:
        raise

    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def verify_authenticode(
    installation_root: Path,
    publisher: str = "EnterpriseDB Corporation",
) -> tuple[int, int]:
    """Verify every EXE and DLL in bin and lib using Windows Authenticode."""
    if os.name != "nt":
        raise RuntimeError("Authenticode verification requires Windows.")

    root = Path(installation_root).expanduser().resolve()

    files = []
    for directory in ("bin", "lib"):
        location = root / directory
        if location.is_dir():
            files.extend(
                path for path in location.rglob("*")
                if path.is_file()
                and path.suffix.lower() in {".exe", ".dll"}
            )

    if not files:
        raise PostgreSQLDistributionError(
            "No PostgreSQL executable or library files were found."
        )

    script = (
        "$ErrorActionPreference = 'Stop'; "
        "$publisher = $args[0]; "
        "$paths = $args[1..($args.Length - 1)]; "
        "$bad = @(); "
        "foreach ($path in $paths) { "
        "$sig = Get-AuthenticodeSignature -LiteralPath $path; "
        "if ($sig.Status -ne 'Valid' -or "
        "$null -eq $sig.SignerCertificate -or "
        "$sig.SignerCertificate.Subject -notlike ('*' + $publisher + '*')) "
        "{ $bad += $path } "
        "}; "
        "if ($bad.Count -gt 0) { "
        "$bad | ForEach-Object { Write-Output $_ }; exit 2 "
        "}; "
        "Write-Output $paths.Count"
    )

    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-Command",
        script,
        publisher,
        *[str(path) for path in files],
    ]

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PostgreSQLDistributionError(
            "Authenticode verification could not be completed."
        ) from exc

    if result.returncode != 0:
        raise PostgreSQLDistributionError(
            "One or more PostgreSQL binaries failed Authenticode "
            "verification. No service should be started."
        )

    return len(files), len(files)
