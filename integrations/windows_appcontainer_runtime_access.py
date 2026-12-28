"""Temporary, least-privilege read/execute access for AppContainer harness runtimes.

The package SID receives access only to the interpreter/runtime directories and
specific launcher entry points needed for one supervised execution. Grants are
revoked after the child Job Object is closed.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any


class WindowsAppContainerRuntimeAccessError(RuntimeError):
    """Required runtime access could not be granted or safely revoked."""


def _is_reparse(path: Path) -> bool:
    if path.is_symlink():
        return True
    checker = getattr(os.path, "isjunction", None)
    return bool(checker(str(path))) if callable(checker) else False


def _checked_path(value: str | os.PathLike[str], *, directory: bool) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise WindowsAppContainerRuntimeAccessError("Runtime paths must be absolute.")
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        raise WindowsAppContainerRuntimeAccessError("A required runtime path is unavailable.") from None
    if _is_reparse(path) or _is_reparse(resolved):
        raise WindowsAppContainerRuntimeAccessError("Runtime paths cannot traverse reparse points.")
    if directory and not resolved.is_dir():
        raise WindowsAppContainerRuntimeAccessError("A runtime directory is invalid.")
    if not directory and not resolved.is_file():
        raise WindowsAppContainerRuntimeAccessError("A runtime file is invalid.")
    return resolved


def _hermes_embedded_runtime(launcher: Path) -> Path:
    try:
        data = launcher.read_bytes()
    except OSError:
        raise WindowsAppContainerRuntimeAccessError("Hermes launcher metadata is unavailable.") from None
    matches = re.findall(
        rb"(?i)(?:[A-Z]:\\|\\\\)[ -~]{1,500}?python(?:w)?\.exe",
        data,
    )
    candidates: list[Path] = []
    for raw in matches:
        value = raw.decode("ascii", errors="ignore").strip().strip('"')
        if " - " in value:
            value = value.split(" - ", 1)[0]
        candidate = Path(value)
        if candidate.is_absolute() and candidate.is_file():
            candidates.append(candidate)
    unique = {os.path.normcase(str(item.resolve())): item.resolve() for item in candidates}
    if len(unique) != 1:
        raise WindowsAppContainerRuntimeAccessError(
            "Hermes launcher must identify exactly one installed Python runtime."
        )
    return next(iter(unique.values())).parent


class WindowsAppContainerRuntimeAccess:
    """Own temporary package-SID ACL grants for a single child process tree."""

    def __init__(
        self,
        package_sid: str,
        *,
        harness_id: str,
        harness_executable: str | os.PathLike[str],
        python_executable: str | os.PathLike[str],
        runner: Any = subprocess.run,
    ) -> None:
        if not isinstance(package_sid, str) or not re.fullmatch(
            r"S-1-15-2-(?:[0-9]+-)*[0-9]+", package_sid
        ):
            raise WindowsAppContainerRuntimeAccessError("AppContainer package SID is invalid.")
        if harness_id not in {"hermes", "omp"}:
            raise WindowsAppContainerRuntimeAccessError("Unsupported harness runtime.")
        if not callable(runner):
            raise TypeError("runner must be callable")
        self.package_sid = package_sid
        self.harness_id = harness_id
        self.harness_executable = _checked_path(harness_executable, directory=False)
        self.python_executable = _checked_path(python_executable, directory=False)
        self._runner = runner
        self._grants: list[tuple[Path, bool]] = []
        self._closed = False

    def _grant(self, path: Path, *, directory: bool) -> None:
        permission = "(OI)(CI)(RX)" if directory else "(RX)"
        try:
            result = self._runner(
                ["icacls", str(path), "/grant", f"*{self.package_sid}:{permission}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except Exception:
            raise WindowsAppContainerRuntimeAccessError(
                "Runtime read/execute access could not be prepared."
            ) from None
        if getattr(result, "returncode", 1) != 0:
            raise WindowsAppContainerRuntimeAccessError(
                "Runtime read/execute access could not be prepared."
            )
        self._grants.append((path, directory))

    def _revoke(self, path: Path) -> None:
        try:
            result = self._runner(
                ["icacls", str(path), "/remove:g", f"*{self.package_sid}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except Exception:
            raise WindowsAppContainerRuntimeAccessError(
                "Temporary runtime access could not be revoked."
            ) from None
        if getattr(result, "returncode", 1) != 0:
            raise WindowsAppContainerRuntimeAccessError(
                "Temporary runtime access could not be revoked."
            )

    def open(self) -> "WindowsAppContainerRuntimeAccess":
        if self._closed or self._grants:
            raise WindowsAppContainerRuntimeAccessError("Runtime access lease cannot be reopened.")
        directories: dict[str, Path] = {}
        files: dict[str, Path] = {}

        def add_directory(path: Path) -> None:
            checked = _checked_path(path, directory=True)
            directories[os.path.normcase(str(checked))] = checked

        def add_file(path: Path) -> None:
            checked = _checked_path(path, directory=False)
            files[os.path.normcase(str(checked))] = checked

        # The wrapper interpreter and its adjacent DLLs must be readable by the
        # AppContainer before the wrapper can start.
        add_directory(self.python_executable.parent)

        # Native harness distributions commonly keep required DLLs beside the
        # executable. Grant only that installation directory, never its parent.
        add_directory(self.harness_executable.parent)
        add_file(self.harness_executable)

        if self.harness_id == "hermes":
            hermes_root = self.harness_executable.parent.parent
            add_directory(_hermes_embedded_runtime(self.harness_executable))
            add_file(hermes_root / "hermes-agent" / "hermes")
            # The package entry point and runtime live below these directories.
            for ancestor in (
                hermes_root,
                hermes_root / "tools",
                hermes_root / "hermes-agent",
            ):
                if ancestor.exists():
                    # Traversal only: do not expose configuration or unrelated
                    # user data stored beside the Hermes installation.
                    checked = _checked_path(ancestor, directory=True)
                    directories.setdefault(os.path.normcase(str(checked)), checked)

        try:
            for path in sorted(directories.values(), key=lambda item: len(str(item))):
                self._grant(path, directory=True)
            for path in sorted(files.values(), key=lambda item: len(str(item))):
                self._grant(path, directory=False)
        except BaseException:
            try:
                self.close()
            except Exception:
                pass
            raise
        return self

    def close(self) -> None:
        if self._closed:
            return
        errors: list[BaseException] = []
        for path, _directory in reversed(self._grants):
            try:
                self._revoke(path)
            except BaseException as exc:
                errors.append(exc)
        if errors:
            # Keep the lease retryable; never claim access was revoked.
            raise WindowsAppContainerRuntimeAccessError(
                "One or more temporary runtime ACL grants remain."
            ) from errors[0]
        self._grants.clear()
        self._closed = True

    def __enter__(self) -> "WindowsAppContainerRuntimeAccess":
        return self.open()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
