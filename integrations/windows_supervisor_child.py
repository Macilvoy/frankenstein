"""Native child-process ownership primitive for the on-demand Windows supervisor.

The supervisor process, never the worker, constructs this object. The Popen
instance retains the native process handle; cancellation is performed through
that handle rather than reopening or terminating a PID. This primitive owns
only the launched process, not arbitrary descendants.
"""
from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


class WindowsSupervisorChildError(RuntimeError):
    """A child process could not be launched or controlled safely."""


class WindowsSupervisorChildProcess:
    """Own one native child handle and its separate stdout/stderr pipes."""

    def __init__(self, process: Any) -> None:
        if not callable(getattr(process, "poll", None)):
            raise TypeError("process must provide poll()")
        if not callable(getattr(process, "terminate", None)):
            raise TypeError("process must provide terminate()")
        if not callable(getattr(process, "kill", None)):
            raise TypeError("process must provide kill()")
        if not callable(getattr(process, "wait", None)):
            raise TypeError("process must provide wait()")
        if getattr(process, "stdout", None) is None or getattr(process, "stderr", None) is None:
            raise TypeError("child stdout and stderr pipes are required")
        self._process = process
        self._lock = threading.RLock()
        self._cancelled = False

    @classmethod
    def launch(
        cls,
        command: Sequence[str],
        *,
        cwd: str | Path,
        environment: Mapping[str, str],
        popen: Any = subprocess.Popen,
    ) -> "WindowsSupervisorChildProcess":
        """Launch without a shell and retain Popen's native process handle.

        The environment is copied for the launch and is not persisted. Callers
        must provision the complete redaction context before starting readers.
        """
        if os.name != "nt":
            raise OSError("Windows supervisor child processes are Windows-only.")
        if isinstance(command, (str, bytes)) or not isinstance(command, Sequence) or not command:
            raise ValueError("command must be a non-empty argument sequence")
        if any(not isinstance(item, str) or not item or "\\x00" in item for item in command):
            raise ValueError("command arguments must be non-empty strings without NUL")
        if not isinstance(cwd, (str, Path)) or not str(cwd):
            raise ValueError("cwd must be an explicit directory")
        if not isinstance(environment, Mapping):
            raise TypeError("environment must be a mapping")
        copied_env: dict[str, str] = {}
        for key, value in environment.items():
            if not isinstance(key, str) or not key or "\\x00" in key or "=" in key:
                raise ValueError("environment contains an invalid key")
            if not isinstance(value, str) or "\\x00" in value:
                raise ValueError("environment contains an invalid value")
            copied_env[key] = value
        try:
            process = popen(
                list(command),
                cwd=str(cwd),
                env=copied_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                shell=False,
                close_fds=True,
                creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            copied_env.clear()
            raise WindowsSupervisorChildError(
                f"Could not launch supervised child ({type(exc).__name__})."
            ) from exc
        copied_env.clear()
        try:
            return cls(process)
        except Exception:
            try:
                process.kill()
                process.wait(timeout=5)
            except Exception:
                pass
            for stream in (getattr(process, "stdout", None), getattr(process, "stderr", None)):
                try:
                    if stream is not None:
                        stream.close()
                except Exception:
                    pass
            raise

    @property
    def pid(self) -> int:
        value = getattr(self._process, "pid", None)
        if type(value) is not int or value <= 0:
            raise WindowsSupervisorChildError("Child process has an invalid PID.")
        return value

    @property
    def stdout(self) -> Any:
        return self._process.stdout

    @property
    def stderr(self) -> Any:
        return self._process.stderr

    @property
    def cancelled(self) -> bool:
        with self._lock:
            return self._cancelled

    def poll_exit_code(self) -> int | None:
        with self._lock:
            value = self._process.poll()
            if value is not None and type(value) is not int:
                raise WindowsSupervisorChildError("Child returned an invalid exit code.")
            return value

    def cancel(self, *, terminate_timeout: float = 3.0, kill_timeout: float = 5.0) -> int:
        """Terminate via the retained process handle; escalate only after timeout."""
        if (
            isinstance(terminate_timeout, bool) or not isinstance(terminate_timeout, (int, float))
            or terminate_timeout < 0 or isinstance(kill_timeout, bool)
            or not isinstance(kill_timeout, (int, float)) or kill_timeout <= 0
        ):
            raise ValueError("cancellation timeouts are invalid")
        with self._lock:
            self._cancelled = True
            current = self._process.poll()
            if current is not None:
                return current
            try:
                self._process.terminate()
            except Exception as exc:
                # A concurrent exit is resolved by polling the same owned handle.
                current = self._process.poll()
                if current is not None:
                    return current
                raise WindowsSupervisorChildError("Could not terminate the supervised child.") from exc
        try:
            return self._process.wait(timeout=float(terminate_timeout))
        except subprocess.TimeoutExpired:
            pass
        try:
            self._process.kill()
            return self._process.wait(timeout=float(kill_timeout))
        except Exception as exc:
            raise WindowsSupervisorChildError("Could not confirm supervised child termination.") from exc

    def close_streams(self) -> None:
        """Close parent pipe handles after the output pump has drained or aborted."""
        for stream in (self._process.stdout, self._process.stderr):
            try:
                stream.close()
            except OSError as exc:
                raise WindowsSupervisorChildError("Could not close a child output pipe.") from exc
