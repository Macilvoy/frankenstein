"""Temporary, least-privilege read/execute access for AppContainer harness runtimes."""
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
    # Resolve parent junctions/symlinks first, then operate only on the
    # canonical target. Reject a reparse-point leaf, but do not reject common
    # redirected ancestors such as Windows profile compatibility junctions.
    if _is_reparse(path):
        raise WindowsAppContainerRuntimeAccessError("Runtime target is a reparse point.")
    if _is_reparse(resolved):
        raise WindowsAppContainerRuntimeAccessError("Resolved runtime target is a reparse point.")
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
    candidates: dict[str, Path] = {}
    for raw in matches:
        value = raw.decode("ascii", errors="ignore").strip().strip('"')
        candidate = Path(value)
        if candidate.is_absolute() and candidate.is_file():
            resolved = candidate.resolve()
            candidates[os.path.normcase(str(resolved))] = resolved.parent
    if len(candidates) != 1:
        raise WindowsAppContainerRuntimeAccessError(
            "Hermes launcher must identify exactly one installed Python runtime."
        )
    return next(iter(candidates.values()))


class WindowsAppContainerRuntimeAccess:
    """Own temporary package-SID ACL grants for one supervised process tree."""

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
        self._grants: list[tuple[Path, str]] = []
        self._closed = False

    def _run_icacls(self, args: list[str], message: str) -> None:
        try:
            result = self._runner(
                ["icacls", *args],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except subprocess.TimeoutExpired:
            raise WindowsAppContainerRuntimeAccessError(
                f"{message} (icacls timed out)."
            ) from None
        except OSError as exc:
            reason = "icacls could not be started"
            if getattr(exc, "winerror", None):
                reason += f" (Windows error {exc.winerror})"
            raise WindowsAppContainerRuntimeAccessError(
                f"{message} ({reason})."
            ) from None
        except Exception as exc:
            raise WindowsAppContainerRuntimeAccessError(
                f"{message} ({type(exc).__name__})."
            ) from None
        if getattr(result, "returncode", 1) != 0:
            stderr = str(getattr(result, "stderr", "") or "").casefold()
            if "access is denied" in stderr or "access denied" in stderr:
                reason = "access denied; the current account cannot change this runtime ACL"
            elif "invalid parameter" in stderr or "invalid parameter" in str(getattr(result, "stdout", "")).casefold():
                reason = "Windows rejected the ACL permission syntax"
            elif "no mapping" in stderr or "no mapping" in str(getattr(result, "stdout", "")).casefold():
                reason = "Windows could not resolve the AppContainer package SID"
            else:
                reason = f"icacls exit code {getattr(result, 'returncode', 'unknown')}"
            raise WindowsAppContainerRuntimeAccessError(
                f"{message} ({reason})."
            )

    def _grant(self, path: Path, permission: str, target: str) -> None:
        # Record before invoking icacls: it may partially apply an ACL and then
        # return an error or time out. Rollback must still attempt revocation.
        self._grants.append((path, target))
        self._run_icacls(
            [str(path), "/grant", f"*{self.package_sid}:{permission}"],
            f"Runtime ACL grant failed for {target}.",
        )

    def open(self) -> "WindowsAppContainerRuntimeAccess":
        if self._closed or self._grants:
            raise WindowsAppContainerRuntimeAccessError("Runtime access lease cannot be reopened.")
        readable_directories: dict[str, Path] = {}
        traversal_directories: dict[str, Path] = {}
        executable_files: dict[str, Path] = {}
        read_files: dict[str, Path] = {}

        def add_directory(target: Path) -> None:
            checked = _checked_path(target, directory=True)
            readable_directories[os.path.normcase(str(checked))] = checked

        def add_traversal(target: Path) -> None:
            if target.exists():
                checked = _checked_path(target, directory=True)
                traversal_directories[os.path.normcase(str(checked))] = checked

        def add_executable(target: Path) -> None:
            checked = _checked_path(target, directory=False)
            executable_files[os.path.normcase(str(checked))] = checked

        def add_read_file(target: Path) -> None:
            checked = _checked_path(target, directory=False)
            read_files[os.path.normcase(str(checked))] = checked

        # Python wrapper runtime and its adjacent DLLs.
        add_directory(self.python_executable.parent)
        # Harness runtime/DLLs adjacent to the native executable.
        add_directory(self.harness_executable.parent)
        add_executable(self.harness_executable)

        if self.harness_id == "hermes":
            hermes_root = self.harness_executable.parent.parent
            add_directory(_hermes_embedded_runtime(self.harness_executable))
            add_read_file(hermes_root / "hermes-agent" / "hermes")
            # Traversal only: no read access to Hermes' global config or data.
            for ancestor in (
                hermes_root,
                hermes_root / "tools",
                hermes_root / "hermes-agent",
            ):
                add_traversal(ancestor)

        try:
            for path in sorted(traversal_directories.values(), key=lambda item: len(str(item))):
                self._grant(path, "(X)", "harness parent-directory traversal")
            for path in sorted(readable_directories.values(), key=lambda item: len(str(item))):
                target = (
                    "Python wrapper runtime directory"
                    if path == self.python_executable.parent
                    else "harness runtime directory"
                    if path == self.harness_executable.parent
                    else "embedded harness runtime directory"
                )
                self._grant(path, "(OI)(CI)(RX)", target)
            for path in sorted(executable_files.values(), key=lambda item: len(str(item))):
                self._grant(
                    path, "(RX)",
                    "Hermes executable" if self.harness_id == "hermes" else "OMP executable",
                )
            for path in sorted(read_files.values(), key=lambda item: len(str(item))):
                self._grant(path, "(R)", "Hermes agent entry point")
        except BaseException as grant_error:
            try:
                self.close()
            except BaseException as cleanup_error:
                raise WindowsAppContainerRuntimeAccessError(
                    "Runtime ACL setup failed "
                    f"({self._safe_stage_error(grant_error)}); "
                    "partial-grant rollback failed "
                    f"({self._safe_stage_error(cleanup_error)})."
                ) from None
            raise grant_error
        return self

    @staticmethod
    def _safe_stage_error(error: BaseException) -> str:
        if isinstance(error, WindowsAppContainerRuntimeAccessError):
            return str(error)
        return type(error).__name__

    def close(self) -> None:
        if self._closed:
            return
        errors: list[BaseException] = []
        for path, target in reversed(self._grants):
            try:
                self._run_icacls(
                    [str(path), "/remove:g", f"*{self.package_sid}"],
                    f"Temporary runtime ACL revocation failed for {target}.",
                )
            except BaseException as exc:
                errors.append(exc)
        if errors:
            raise WindowsAppContainerRuntimeAccessError(
                f"{len(errors)} temporary runtime ACL revocation(s) failed "
                f"({self._safe_stage_error(errors[0])})."
            ) from None
        self._grants.clear()
        self._closed = True

    def __enter__(self) -> "WindowsAppContainerRuntimeAccess":
        return self.open()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()
