"""AppContainer-backed suspended harness child with ordered profile ownership."""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from integrations.windows_appcontainer_profile import WindowsAppContainerProfile
from integrations.windows_supervisor_suspended_child import WindowsSuspendedChildProcess


class WindowsAppContainerChildError(RuntimeError):
    """An AppContainer harness child could not be owned safely."""


def _safe_creation_failure(error: BaseException) -> str:
    """Summarize setup failures without exposing paths or arguments."""
    from integrations.windows_appcontainer_runtime_access import (
        WindowsAppContainerRuntimeAccessError,
    )

    if isinstance(error, WindowsAppContainerRuntimeAccessError):
        return str(error)
    if isinstance(error, OSError):
        operation = None
        if len(error.args) > 1 and isinstance(error.args[1], str):
            match = re.match(r"^([A-Za-z][A-Za-z0-9_]{0,63}) failed", error.args[1])
            if match:
                operation = match.group(1)
        code = getattr(error, "winerror", None)
        if isinstance(code, int):
            return f"{operation or 'Windows API'} (Windows error {code})"
        return operation or "Windows process creation error"
    return type(error).__name__


def _safe_cleanup_failure(error: BaseException) -> str:
    # Runtime-access exceptions are authored to contain only fixed, redacted
    # stage/reason text. Never surface arbitrary exception messages here.
    from integrations.windows_appcontainer_runtime_access import (
        WindowsAppContainerRuntimeAccessError,
    )

    if isinstance(error, WindowsAppContainerRuntimeAccessError):
        return str(error)
    return type(error).__name__


class WindowsAppContainerChildProcess:
    """Own profile and suspended child as one lifetime.

    Per-execution profiles are deleted only after the kill-on-close Job Object
    and process handles have been closed successfully. Inference-enabled tasks
    use a stable task-scoped profile whose private LocalAppData (AC) directory
    retains native harness sessions across attempts; it is deleted only by explicit task
    profile cleanup. If process teardown is uncertain, the profile is
    deliberately retained rather than removed under a live process.
    """

    def __init__(self, profile: Any, child: Any, runtime_access: Any | None = None) -> None:
        if not callable(getattr(profile, "close", None)):
            raise TypeError("profile must provide close()")
        if not callable(getattr(child, "close", None)):
            raise TypeError("child must provide close()")
        self._profile = profile
        self._child = child
        self._runtime_access = runtime_access
        self._closed = False

    @classmethod
    def create_suspended(
        cls, command, *, cwd, environment, execution_id: str,
        task_id: str | None = None,
        profile_factory=WindowsAppContainerProfile.create,
        task_profile_factory=WindowsAppContainerProfile.create_for_task,
        child_factory=WindowsSuspendedChildProcess.create_suspended,
        runtime_access_factory=None,
    ) -> "WindowsAppContainerChildProcess":
        if task_id is not None and (
            not isinstance(task_id, str) or not task_id or len(task_id) > 256
        ):
            raise WindowsAppContainerChildError("Task identity is invalid.")
        profile = (
            task_profile_factory(task_id)
            if task_id is not None
            else profile_factory(execution_id)
        )
        child_environment = dict(environment)
        runtime_access = None
        try:
            if task_id is not None:
                local_app_data = Path(profile.local_app_data_path)
                if not local_app_data.is_absolute():
                    raise WindowsAppContainerChildError(
                        "AppContainer local application data path is not absolute."
                    )
                temporary_directory = local_app_data / "Temp"
                roaming_directory = local_app_data / "Roaming"
                state_root = local_app_data / "Frankenstein" / "harness-state"
                temporary_directory.mkdir(parents=True, exist_ok=True)
                roaming_directory.mkdir(parents=True, exist_ok=True)
                state_root.mkdir(parents=True, exist_ok=True)
                child_environment["LOCALAPPDATA"] = str(local_app_data)
                child_environment["APPDATA"] = str(roaming_directory)
                child_environment["USERPROFILE"] = str(local_app_data)
                child_environment["HOME"] = str(local_app_data)
                drive, home_path = os.path.splitdrive(str(local_app_data))
                child_environment["HOMEDRIVE"] = drive
                child_environment["HOMEPATH"] = home_path
                child_environment["TEMP"] = str(temporary_directory)
                child_environment["TMP"] = str(temporary_directory)
                child_environment["FRANKENSTEIN_HARNESS_STATE_ROOT"] = str(state_root)
                child_environment["FRANKENSTEIN_TASK_ID"] = task_id
            if runtime_access_factory is not None:
                if not callable(runtime_access_factory):
                    raise TypeError("runtime_access_factory must be callable")
                runtime_access = runtime_access_factory(profile.package_sid)
                opener = getattr(runtime_access, "open", None)
                if not callable(opener):
                    raise TypeError("runtime access lease must provide open()")
                opener()
            child = child_factory(
                command, cwd=cwd, environment=child_environment,
                appcontainer_sid=profile.package_sid,
            )
        except BaseException as creation_error:
            # Revoke any runtime grants before releasing the profile. Preserve
            # both failure stages: the original Win32 error identifies why
            # CreateProcess failed, while cleanup failure means the profile
            # must remain available for safe manual recovery.
            if runtime_access is not None:
                try:
                    runtime_access.close()
                except Exception as cleanup_error:
                    raise WindowsAppContainerChildError(
                        "AppContainer child creation failed "
                        f"({_safe_creation_failure(creation_error)}); "
                        "runtime access cleanup also failed "
                        f"({_safe_cleanup_failure(cleanup_error)}). "
                        "The task profile was retained."
                    ) from None
            try:
                profile.close()
            except Exception as profile_error:
                raise WindowsAppContainerChildError(
                    "AppContainer child creation failed "
                    f"({_safe_creation_failure(creation_error)}); "
                    f"profile cleanup failed ({type(profile_error).__name__})."
                ) from None
            raise
        return cls(profile, child, runtime_access)

    @property
    def pid(self) -> int:
        return self._child.pid

    @property
    def job_handle(self) -> int:
        return self._child.job_handle

    @property
    def stdout(self):
        return self._child.stdout

    @property
    def stderr(self):
        return self._child.stderr

    @property
    def package_sid(self) -> str:
        return self._profile.package_sid

    @property
    def profile_name(self) -> str:
        return self._profile.name

    @property
    def resumed(self) -> bool:
        return self._child.resumed

    def resume(self) -> None:
        self._child.resume()

    def poll_exit_code(self):
        return self._child.poll_exit_code()

    def wait(self, timeout=None):
        return self._child.wait(timeout)

    def terminate(self):
        return self._child.terminate()

    def cancel(self):
        return self._child.cancel()

    def close(self) -> None:
        if self._closed:
            return
        # Do not delete the profile if process/job teardown cannot be confirmed.
        self._child.close()
        if self._runtime_access is not None:
            self._runtime_access.close()
        self._profile.close()
        self._closed = True
