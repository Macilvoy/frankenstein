from __future__ import annotations

import os
import shutil
import re
import subprocess

from core.environment.postgresql_distribution import (
    POSTGRESQL_WINDOWS_X64,
    download_verified_archive,
    extract_verified_archive,
    verify_authenticode,
)
from pathlib import Path

from core.environment.services import (
    ServiceInspection,
    ServiceOperationResult,
)


class WindowsPostgreSQLAdapter:
    """Read-only discovery adapter for existing Windows PostgreSQL services.

    Installation and lifecycle changes remain deliberately unavailable until
    the verified installer and ownership controls are implemented.
    """

    identifier = "postgresql"

    def __init__(self) -> None:
        if os.name != "nt":
            raise RuntimeError(
                "WindowsPostgreSQLAdapter is only available on Windows."
            )

    @staticmethod
    def _run(arguments: list[str]) -> str:
        try:
            result = subprocess.run(
                arguments,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""

        if result.returncode != 0:
            return ""

        return (result.stdout or "") + "\n" + (result.stderr or "")

    @staticmethod
    def _service_names() -> tuple[str, ...]:
        output = WindowsPostgreSQLAdapter._run(
            ["sc.exe", "query", "state=", "all"]
        )
        names = re.findall(
            r"SERVICE_NAME:\s*(postgresql[^\s]*)",
            output,
            flags=re.IGNORECASE,
        )
        return tuple(dict.fromkeys(names))

    @staticmethod
    def _service_state(name: str) -> str:
        output = WindowsPostgreSQLAdapter._run(
            ["sc.exe", "query", name]
        )
        match = re.search(
            r"STATE\s*:\s*\d+\s+([A-Z_]+)",
            output,
            flags=re.IGNORECASE,
        )
        return match.group(1).upper() if match else "UNKNOWN"

    @staticmethod
    def _service_image_path(name: str) -> str:
        try:
            import winreg

            key_path = (
                r"SYSTEM\CurrentControlSet\Services\\" + name
            )
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                key_path,
                0,
                winreg.KEY_READ,
            ) as key:
                value, _ = winreg.QueryValueEx(key, "ImagePath")
                return str(value)
        except (OSError, ImportError):
            return ""

    @staticmethod
    def _extract_data_path(image_path: str) -> str | None:
        patterns = (
            r'-D\s+"([^"]+)"',
            r'-D\s+([^\s"]+)',
            r'--pgdata\s+"([^"]+)"',
        )
        for pattern in patterns:
            match = re.search(pattern, image_path, re.IGNORECASE)
            if match:
                return match.group(1)
        return None

    @staticmethod
    def _is_managed(image_path: str) -> bool:
        if not image_path:
            return False

        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            return False

        managed_root = (
            Path(local_app_data)
            / "Frankenstein"
            / "runtime"
            / "postgresql"
        )

        # Windows service ImagePath values commonly contain a quoted
        # executable followed by arguments. Ownership is determined from the
        # executable path only, never from the complete command line.
        executable_match = re.match(
            r'^\\s*(?:"([^"]+)"|(\\S+))',
            image_path,
        )
        if executable_match is None:
            return False
        executable_path = executable_match.group(1) or executable_match.group(2)

        normalized = os.path.normcase(os.path.abspath(executable_path))
        root = os.path.normcase(os.path.abspath(str(managed_root)))

        try:
            return os.path.commonpath((normalized, root)) == root
        except ValueError:
            # Different Windows drives (or otherwise incomparable paths)
            # cannot establish ownership.
            return False

    @staticmethod
    def _portable_installations() -> tuple[tuple[str, str | None], ...]:
        """Find PostgreSQL binaries in bounded, known locations.

        This method does not execute discovered binaries.
        """
        candidates: dict[str, str | None] = {}

        roots = []

        for variable in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            value = os.environ.get(variable)
            if value:
                roots.append(Path(value))

        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            roots.append(
                Path(local_app_data)
                / "Frankenstein"
                / "runtime"
                / "postgresql"
            )

        for root in roots:
            if not root.is_dir():
                continue

            if root.name.casefold() == "postgresql":
                search_root = root
            else:
                search_root = root / "PostgreSQL"

            if not search_root.is_dir():
                continue

            try:
                version_dirs = sorted(
                    (
                        item for item in search_root.iterdir()
                        if item.is_dir()
                        and item.name[:1].isdigit()
                    ),
                    key=lambda item: item.name,
                    reverse=True,
                )
            except OSError:
                continue

            for version_dir in version_dirs[:8]:
                binary = version_dir / "bin" / "postgres.exe"
                if binary.is_file():
                    candidates[str(binary.resolve()).casefold()] = (
                        str(binary.resolve()),
                        version_dir.name,
                    )

            # A managed runtime may store binaries directly under its root.
            direct_binary = search_root / "bin" / "postgres.exe"
            if direct_binary.is_file():
                candidates[str(direct_binary.resolve()).casefold()] = (
                    str(direct_binary.resolve()),
                    None,
                )

        # Resolve PATH entries without executing them.
        for executable in ("postgres.exe", "pg_ctl.exe"):
            discovered = shutil.which(executable)
            if discovered:
                path = Path(discovered)
                if path.is_file():
                    resolved = str(path.resolve())
                    candidates.setdefault(
                        resolved.casefold(),
                        (resolved, None),
                    )

        return tuple(candidates.values())

    def _managed_process_manager(self):
        from core.environment.postgresql_process import (
            PostgreSQLProcessManager,
        )

        local = os.environ.get("LOCALAPPDATA")
        if not local:
            raise RuntimeError("LOCALAPPDATA is unavailable.")

        base = Path(local) / "Frankenstein"
        installation = (
            base / "runtime" / "postgresql"
            / POSTGRESQL_WINDOWS_X64.version
        )
        data = base / "data" / "postgresql" / "18"

        if not installation.is_dir() or not data.is_dir():
            raise RuntimeError(
                "Managed PostgreSQL installation or cluster is missing."
            )

        return PostgreSQLProcessManager(
            installation_root=installation,
            data_path=data,
            log_path=base / "logs" / "postgresql" / "postgresql.log",
        )

    def inspect(self) -> ServiceInspection:
        names = self._service_names()

        if not names:
            portable = self._portable_installations()

            if not portable:
                return ServiceInspection(
                    identifier=self.identifier,
                    state="not_installed",
                    ownership="unknown",
                    diagnostic=(
                        "No PostgreSQL Windows service or binary was found "
                        "in the bounded discovery locations."
                    ),
                )

            executable, version = portable[0]
            managed = self._is_managed(executable)

            if managed and version == POSTGRESQL_WINDOWS_X64.version:
                local = os.environ.get("LOCALAPPDATA")
                data = (
                    Path(local) / "Frankenstein"
                    / "data" / "postgresql" / "18"
                ) if local else None

                if data is not None and data.is_dir():
                    try:
                        status = self._managed_process_manager().status()
                        return ServiceInspection(
                            identifier=self.identifier,
                            state=(
                                "ready" if status.ready
                                else "degraded" if status.running
                                else "stopped"
                            ),
                            ownership="frankenstein_managed",
                            version=version,
                            executable_path=executable,
                            data_path=str(data),
                            active=status.running,
                            healthy=status.ready,
                            diagnostic=status.diagnostic,
                        )
                    except (OSError, RuntimeError):
                        pass

            return ServiceInspection(
                identifier=self.identifier,
                state="installed",
                ownership=(
                    "frankenstein_managed" if managed else "unknown"
                ),
                version=version,
                executable_path=executable,
                active=None,
                healthy=None,
                diagnostic=(
                    f"Found {len(portable)} PostgreSQL binary candidate(s). "
                    "No service registration was found. "
                    "Binary version and database readiness have not been "
                    "executed or verified."
                ),
            )

        observations = []
        for name in names:
            state = self._service_state(name)
            image_path = self._service_image_path(name)
            data_path = self._extract_data_path(image_path)

            observations.append(
                (name, state, image_path, data_path)
            )

        running = [
            item for item in observations
            if item[1] == "RUNNING"
        ]

        selected = running[0] if running else observations[0]
        name, state, image_path, data_path = selected

        ownership = (
            "frankenstein_managed"
            if self._is_managed(image_path)
            else "user_owned"
        )

        active = state == "RUNNING"
        service_state = "installed" if active else "stopped"

        details = [
            f"Windows service: {name}",
            f"Windows state: {state}",
        ]
        if len(observations) > 1:
            details.append(
                f"Additional PostgreSQL services discovered: "
                f"{len(observations) - 1}"
            )
        if not image_path:
            details.append("Service executable path could not be read.")
        if not data_path:
            details.append("Service data directory could not be identified.")

        return ServiceInspection(
            identifier=self.identifier,
            state=service_state if state in {"RUNNING", "STOPPED"} else "unknown",
            ownership=ownership,
            executable_path=image_path or None,
            data_path=data_path,
            active=active,
            healthy=None,
            diagnostic="; ".join(details),
        )

    def health_check(self) -> ServiceInspection:
        current = self.inspect()

        if current.ownership != "frankenstein_managed":
            return current

        if not current.data_path:
            return current

        try:
            status = self._managed_process_manager().status()
            return ServiceInspection(
                identifier=self.identifier,
                state=(
                    "ready" if status.ready
                    else "degraded" if status.running
                    else "stopped"
                ),
                ownership="frankenstein_managed",
                version=current.version,
                executable_path=current.executable_path,
                data_path=current.data_path,
                active=status.running,
                healthy=status.ready,
                diagnostic=status.diagnostic,
            )
        except (OSError, RuntimeError) as exc:
            return ServiceInspection(
                identifier=current.identifier,
                state="degraded",
                ownership=current.ownership,
                version=current.version,
                executable_path=current.executable_path,
                data_path=current.data_path,
                active=None,
                healthy=False,
                diagnostic=f"PostgreSQL health check failed: {exc}",
            )

    def install(self) -> ServiceOperationResult:
        """Install verified PostgreSQL binaries into Frankenstein's runtime.

        This operation does not initialize a database, register a Windows
        service, create credentials, or start PostgreSQL.
        """
        if os.name != "nt":
            raise RuntimeError(
                "The managed PostgreSQL installer currently supports Windows only."
            )

        local_app_data = os.environ.get("LOCALAPPDATA")
        if not local_app_data:
            raise RuntimeError(
                "LOCALAPPDATA is unavailable; refusing an ambiguous install path."
            )

        runtime_root = (
            Path(local_app_data)
            / "Frankenstein"
            / "runtime"
            / "postgresql"
        )

        version_root = runtime_root / POSTGRESQL_WINDOWS_X64.version
        download_root = (
            Path(local_app_data)
            / "Frankenstein"
            / "downloads"
            / "postgresql"
        )

        if version_root.exists():
            raise FileExistsError(
                "PostgreSQL destination already exists; refusing to overwrite it."
            )

        runtime_root.mkdir(parents=True, exist_ok=True)
        download_root.mkdir(parents=True, exist_ok=True)

        archive = download_verified_archive(
            POSTGRESQL_WINDOWS_X64,
            download_root,
        )

        installed = False
        try:
            extract_verified_archive(
                archive,
                version_root,
                POSTGRESQL_WINDOWS_X64,
            )
            installed = True

            executable_count, verified_count = verify_authenticode(
                version_root,
                publisher=POSTGRESQL_WINDOWS_X64.publisher,
            )

            if executable_count == 0 or executable_count != verified_count:
                raise RuntimeError(
                    "PostgreSQL Authenticode verification was incomplete."
                )

            postgres_exe = version_root / "bin" / "postgres.exe"
            if not postgres_exe.is_file():
                raise RuntimeError(
                    "PostgreSQL server executable is missing after installation."
                )

            return ServiceOperationResult(
                identifier=self.identifier,
                success=True,
                state="installed",
                diagnostic=(
                    f"Installed PostgreSQL {POSTGRESQL_WINDOWS_X64.version} "
                    f"and verified {verified_count} signed executable/library "
                    "files. Database initialization and service startup "
                    "were not performed."
                ),
                changed=True,
            )

        except Exception:
            if installed and version_root.exists():
                shutil.rmtree(version_root)
            raise

    def start(self) -> ServiceOperationResult:
        current = self.inspect()

        if current.ownership != "frankenstein_managed":
            raise PermissionError(
                "Refusing to start a PostgreSQL instance not owned by Frankenstein."
            )

        try:
            status = self._managed_process_manager().start()
            return ServiceOperationResult(
                identifier=self.identifier,
                success=status.ready,
                state="ready" if status.ready else "degraded",
                diagnostic=status.diagnostic,
                changed=True,
            )
        except Exception as exc:
            return ServiceOperationResult(
                identifier=self.identifier,
                success=False,
                state="degraded",
                diagnostic=f"Managed PostgreSQL startup failed: {exc}",
                changed=False,
            )

    def stop(self) -> ServiceOperationResult:
        current = self.inspect()

        if current.ownership != "frankenstein_managed":
            raise PermissionError(
                "Refusing to stop a PostgreSQL instance not owned by Frankenstein."
            )

        try:
            status = self._managed_process_manager().stop()
            return ServiceOperationResult(
                identifier=self.identifier,
                success=not status.running,
                state="stopped",
                diagnostic=status.diagnostic,
                changed=True,
            )
        except Exception as exc:
            return ServiceOperationResult(
                identifier=self.identifier,
                success=False,
                state="degraded",
                diagnostic=f"Managed PostgreSQL shutdown failed: {exc}",
                changed=False,
            )
