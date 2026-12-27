from __future__ import annotations

import ctypes
import os
import socket
import subprocess
import time

from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path


class PostgreSQLProcessError(RuntimeError):
    pass


@dataclass(frozen=True)
class PostgreSQLProcessStatus:
    running: bool
    ready: bool
    pid: int | None
    diagnostic: str


class PostgreSQLProcessManager:
    """Manage Frankenstein's dedicated persistent PostgreSQL cluster."""

    def __init__(
        self,
        installation_root: Path,
        data_path: Path,
        log_path: Path,
        host: str = "127.0.0.1",
        port: int = 5432,
        startup_timeout: int = 60,
    ) -> None:
        if os.name != "nt":
            raise PostgreSQLProcessError(
                "This process manager currently supports Windows only."
            )

        if host != "127.0.0.1":
            raise ValueError("Only IPv4 loopback is supported.")

        if not 1024 <= port <= 65535:
            raise ValueError("Invalid PostgreSQL port.")

        self.installation_root = Path(installation_root).resolve()
        self.data_path = Path(data_path).resolve()
        self.log_path = Path(log_path).resolve()
        self.host = host
        self.port = port
        self.startup_timeout = startup_timeout

        self.pg_ctl = self.installation_root / "bin" / "pg_ctl.exe"
        self.pg_isready = self.installation_root / "bin" / "pg_isready.exe"

    def _validate_cluster(self) -> None:
        for binary in (self.pg_ctl, self.pg_isready):
            if not binary.is_file():
                raise FileNotFoundError(binary)

        if not (self.data_path / "PG_VERSION").is_file():
            raise PostgreSQLProcessError(
                "PostgreSQL data directory is not initialized."
            )

        version = (self.data_path / "PG_VERSION").read_text(
            encoding="ascii"
        ).strip()

        if version != "18":
            raise PostgreSQLProcessError(
                "Unexpected PostgreSQL cluster major version."
            )

        config = (self.data_path / "postgresql.conf").read_text(
            encoding="utf-8"
        )

        if "listen_addresses = '127.0.0.1'" not in config:
            raise PostgreSQLProcessError(
                "Local-only listen configuration is missing."
            )

        if f"port = {self.port}" not in config:
            raise PostgreSQLProcessError(
                "Configured PostgreSQL port does not match."
            )

    def _run(
        self,
        arguments: list[str],
        timeout: int = 15,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                arguments,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                shell=False,
                creationflags=getattr(
                    subprocess,
                    "CREATE_NO_WINDOW",
                    0,
                ),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PostgreSQLProcessError(
                "PostgreSQL process command failed."
            ) from exc

    def _pid(self) -> int | None:
        pid_file = self.data_path / "postmaster.pid"

        if not pid_file.is_file():
            return None

        try:
            value = int(
                pid_file.read_text(encoding="ascii").splitlines()[0].strip()
            )
            return value if value > 0 else None
        except (ValueError, IndexError, OSError):
            return None

    def _port_is_available(self) -> bool:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(1.0)
            return sock.connect_ex((self.host, self.port)) != 0

    @staticmethod
    def _pid_process_is_alive(pid: int) -> bool:
        """Check a Windows PID without ever signalling or terminating it.

        os.kill(pid, 0) is unsafe on Windows: non-console signal values are
        implemented with TerminateProcess. Use OpenProcess and
        GetExitCodeProcess instead. Access-denied and other ambiguous states
        fail closed; only ERROR_INVALID_PARAMETER proves the PID is absent.
        """
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        process_query_limited_information = 0x1000
        still_active = 259
        error_invalid_parameter = 87

        kernel32.OpenProcess.argtypes = (
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        )
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(wintypes.DWORD),
        )
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(
            process_query_limited_information, False, pid
        )
        if not handle:
            error = ctypes.get_last_error()
            if error == error_invalid_parameter:
                return False
            raise PostgreSQLProcessError(
                "Cannot safely determine whether the PostgreSQL PID is alive "
                f"(Windows error {error})."
            )

        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(
                handle, ctypes.byref(exit_code)
            ):
                error = ctypes.get_last_error()
                raise PostgreSQLProcessError(
                    "Cannot safely determine whether the PostgreSQL PID is alive "
                    f"(Windows error {error})."
                )
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)

    def _remove_verified_stale_pid_file(self) -> bool:
        """Remove a PID file only after proving it is stale and cluster-owned.

        The PID file must identify this exact data directory and configured
        port, the recorded PID must not exist, and the TCP port must be free.
        Any malformed, changed, or ambiguous state is left untouched.
        """
        pid_file = self.data_path / "postmaster.pid"
        if not pid_file.is_file():
            return False

        try:
            original = pid_file.read_bytes()
            lines = original.decode("utf-8", errors="strict").splitlines()
            if len(lines) < 4:
                raise PostgreSQLProcessError(
                    "postmaster.pid is incomplete; refusing automatic recovery."
                )
            pid = int(lines[0].strip())
            recorded_data = Path(lines[1].strip()).resolve()
            recorded_port = int(lines[3].strip())
        except (OSError, UnicodeError, ValueError, IndexError) as exc:
            raise PostgreSQLProcessError(
                "postmaster.pid is malformed or unreadable; refusing automatic recovery."
            ) from exc

        if (
            pid <= 0
            or pid > 0xFFFFFFFF
            or os.path.normcase(str(recorded_data)) != os.path.normcase(str(self.data_path))
        ):
            raise PostgreSQLProcessError(
                "postmaster.pid does not identify this managed cluster; refusing automatic recovery."
            )
        if recorded_port != self.port:
            raise PostgreSQLProcessError(
                "postmaster.pid port does not match this managed cluster; refusing automatic recovery."
            )
        if self._pid_process_is_alive(pid):
            raise PostgreSQLProcessError(
                "The PID recorded in postmaster.pid still exists; refusing to remove it."
            )
        if not self._port_is_available():
            raise PostgreSQLProcessError(
                "PostgreSQL's port is occupied; refusing to remove postmaster.pid."
            )

        try:
            if pid_file.read_bytes() != original:
                raise PostgreSQLProcessError(
                    "postmaster.pid changed during recovery; refusing to remove it."
                )
            pid_file.unlink()
        except OSError as exc:
            raise PostgreSQLProcessError(
                "Could not remove the verified stale postmaster.pid."
            ) from exc
        return True

    def _ready(self) -> bool:
        result = self._run(
            [
                str(self.pg_isready),
                "-h", self.host,
                "-p", str(self.port),
                "-t", "2",
            ],
            timeout=5,
        )
        return result.returncode == 0

    def status(self) -> PostgreSQLProcessStatus:
        self._validate_cluster()

        result = self._run(
            [str(self.pg_ctl), "-D", str(self.data_path), "status"],
            timeout=10,
        )

        pid = self._pid()
        running = result.returncode == 0 and pid is not None
        ready = running and self._ready()

        if running and ready:
            diagnostic = "Managed PostgreSQL cluster is running and ready."
        elif running:
            diagnostic = "PostgreSQL process exists but is not ready."
        elif pid is not None:
            diagnostic = "PID file exists but pg_ctl cannot verify the server."
        else:
            diagnostic = "Managed PostgreSQL cluster is stopped."

        return PostgreSQLProcessStatus(
            running=running,
            ready=ready,
            pid=pid,
            diagnostic=diagnostic,
        )

    def start(self) -> PostgreSQLProcessStatus:
        self._validate_cluster()

        current = self.status()
        if current.running:
            if current.ready:
                return current
            raise PostgreSQLProcessError(
                "PostgreSQL appears to be running but is not ready; "
                "refusing to start another instance."
            )

        if not self._port_is_available():
            raise PostgreSQLProcessError(
                "Port is occupied. Refusing to start PostgreSQL."
            )

        # Recover only a proven stale PID file. A live PID, mismatched cluster
        # identity, occupied port, or ambiguous OS error remains untouched.
        self._remove_verified_stale_pid_file()

        self.log_path.parent.mkdir(parents=True, exist_ok=True)

        result = self._run(
            [
                str(self.pg_ctl),
                "-D", str(self.data_path),
                "-l", str(self.log_path),
                "-w",
                "-t", str(self.startup_timeout),
                "start",
            ],
            timeout=self.startup_timeout + 15,
        )

        if result.returncode != 0:
            raise PostgreSQLProcessError(
                "pg_ctl could not start the managed cluster. "
                "Inspect the PostgreSQL server log."
            )

        # pg_ctl -w has already waited for startup completion.
        # Perform one authoritative status/readiness check rather than
        # starting a second full startup-timeout polling period.
        current = self.status()
        if current.running and current.ready:
            return current

        raise PostgreSQLProcessError(
            "pg_ctl reported startup success, but PostgreSQL did not "
            "pass the final process and readiness checks. "
            "Inspect the server log; the process may still be running."
        )

    def stop(self) -> PostgreSQLProcessStatus:
        self._validate_cluster()

        current = self.status()

        if not current.running:
            if current.pid is not None:
                raise PostgreSQLProcessError(
                    "Unverified PID file exists. Refusing to stop or remove it."
                )
            return current

        result = self._run(
            [
                str(self.pg_ctl),
                "-D", str(self.data_path),
                "-m", "fast",
                "-w",
                "-t", "60",
                "stop",
            ],
            timeout=75,
        )

        if result.returncode != 0:
            raise PostgreSQLProcessError(
                "PostgreSQL shutdown failed. Inspect the server log."
            )

        stopped = self.status()

        if stopped.running or stopped.pid is not None:
            raise PostgreSQLProcessError(
                "PostgreSQL did not fully stop."
            )

        return stopped
