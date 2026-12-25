"""Windows SCM host for the shared Frankenstein worker lifecycle.

The optional pywin32 dependency is imported only on Windows service hosts.
Task Scheduler remains a separate, lower-trust deployment mode.
"""
from __future__ import annotations

import json
import math
import os
import threading
from dataclasses import dataclass
from pathlib import Path

_DEFAULT_CONFIG = (
    Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    / "Frankenstein" / "services" / "worker" / "service.json"
)
_REQUIRED_CONFIG_KEYS = frozenset({
    "version",
    "worker_id",
    "config_root",
    "authorization_policy",
    "project_registry_dir",
    "global_resource_root",
})
_OPTIONAL_CONFIG_KEYS = frozenset({
    "runtime_root",
    "poll_interval_seconds",
    "max_active_executions",
    "max_recoveries_per_cycle",
    "max_consecutive_failures",
    "maximum_backoff_seconds",
    "shutdown_timeout_seconds",
})


def _absolute_path(value: object, field: str, *, required: bool = True) -> Path | None:
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} must be a non-empty absolute path.")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"{field} must be an absolute path.")
    return path


@dataclass(frozen=True, slots=True)
class WindowsScmWorkerConfig:
    worker_id: str
    config_root: Path
    authorization_policy: Path
    project_registry_dir: Path
    runtime_root: Path | None = None
    global_resource_root: Path | None = None
    poll_interval_seconds: float = 1.0
    max_active_executions: int = 1
    max_recoveries_per_cycle: int = 2
    max_consecutive_failures: int = 5
    maximum_backoff_seconds: float = 30.0
    shutdown_timeout_seconds: float = 60.0

    @classmethod
    def from_file(cls, path: str | Path | None = None) -> "WindowsScmWorkerConfig":
        config_path = Path(path) if path is not None else _DEFAULT_CONFIG
        if not config_path.is_absolute():
            raise ValueError("SCM service configuration path must be absolute.")
        if config_path.is_symlink() or not config_path.is_file():
            raise ValueError("SCM service configuration must be an existing regular file.")
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError("Duplicate JSON configuration key.")
                result[key] = value
            return result

        try:
            raw = json.loads(
                config_path.read_text(encoding="utf-8"),
                object_pairs_hook=unique_object,
            )
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            raise ValueError("SCM service configuration cannot be read.") from exc
        if not isinstance(raw, dict):
            raise ValueError("SCM service configuration must be a JSON object.")
        keys = set(raw)
        if not _REQUIRED_CONFIG_KEYS.issubset(keys) or keys - (
            _REQUIRED_CONFIG_KEYS | _OPTIONAL_CONFIG_KEYS
        ):
            raise ValueError("SCM service configuration has missing or unknown fields.")
        if type(raw["version"]) is not int or raw["version"] != 1:
            raise ValueError("Unsupported SCM service configuration version.")
        worker_id = raw["worker_id"]
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be a non-empty string.")

        def positive_number(name: str, default: float) -> float:
            value = raw.get(name, default)
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{name} must be a positive number.")
            if not math.isfinite(value) or value <= 0:
                raise ValueError(f"{name} must be a finite positive number.")
            return float(value)

        def positive_integer(name: str, default: int) -> int:
            value = raw.get(name, default)
            if type(value) is not int or value < 1:
                raise ValueError(f"{name} must be a positive integer.")
            return value

        config_root = _absolute_path(raw["config_root"], "config_root")
        policy = _absolute_path(raw["authorization_policy"], "authorization_policy")
        registry = _absolute_path(raw["project_registry_dir"], "project_registry_dir")
        runtime_root = _absolute_path(raw.get("runtime_root"), "runtime_root", required=False)
        global_root = _absolute_path(
            raw["global_resource_root"], "global_resource_root"
        )
        assert (
            config_root is not None and policy is not None
            and registry is not None and global_root is not None
        )
        if config_root.is_symlink() or not config_root.is_dir():
            raise ValueError("config_root must be an existing real directory.")
        if registry.is_symlink() or not registry.is_dir():
            raise ValueError("project_registry_dir must be an existing real directory.")
        for filename in (
            "orchestration-database.json",
            "credential-references.json",
            "credential-authorization-policy.json",
        ):
            candidate = config_root / filename
            if candidate.is_symlink() or not candidate.is_file():
                raise ValueError(
                    f"SCM service configuration is missing required file: {filename}"
                )
        if policy.is_symlink() or not policy.is_file():
            raise ValueError("authorization_policy must be an existing regular file.")
        if runtime_root is not None and (runtime_root.is_symlink() or not runtime_root.is_dir()):
            raise ValueError("runtime_root must be an existing directory when supplied.")
        if global_root.is_symlink() or not global_root.is_dir():
            raise ValueError("global_resource_root must be an existing real directory.")

        poll_interval = positive_number("poll_interval_seconds", 1.0)
        maximum_backoff = positive_number("maximum_backoff_seconds", 30.0)
        if maximum_backoff < poll_interval:
            raise ValueError("maximum_backoff_seconds must be >= poll_interval_seconds.")

        return cls(
            worker_id=worker_id,
            config_root=config_root,
            authorization_policy=policy,
            project_registry_dir=registry,
            runtime_root=runtime_root,
            global_resource_root=global_root,
            poll_interval_seconds=poll_interval,
            max_active_executions=positive_integer("max_active_executions", 1),
            max_recoveries_per_cycle=positive_integer("max_recoveries_per_cycle", 2),
            max_consecutive_failures=positive_integer("max_consecutive_failures", 5),
            maximum_backoff_seconds=maximum_backoff,
            shutdown_timeout_seconds=positive_number("shutdown_timeout_seconds", 60.0),
        )


def _run_worker_service(
    config: WindowsScmWorkerConfig,
    *,
    stop_requested: threading.Event,
    report_starting,
    report_running,
    report_stopping,
) -> int:
    """Compose the existing application and worker lifecycles inside SCM."""
    from core.application import create_application
    from core.policies.task_authorization import JsonTaskAuthorizationPolicy
    from core.projects.location_registry import ProjectLocationRegistry
    from integrations.worker_host import WorkerHost

    report_starting()
    policy = JsonTaskAuthorizationPolicy.from_file(
        config.authorization_policy,
        expected_worker_id=config.worker_id,
    )
    report_starting()
    application = create_application(
        auto_activate_integrations=False,
        database_bootstrap_config_root=config.config_root,
        location_registry=ProjectLocationRegistry(
            registry_dir=config.project_registry_dir
        ),
        runtime_root=config.runtime_root,
        global_resource_root=config.global_resource_root,
    )
    result = None
    try:
        application.authorization_evaluator = policy
        application.policy_context_provider = policy.policy_context
        report_starting()
        service = application.create_worker_service(
            worker_id=config.worker_id,
            poll_interval_seconds=config.poll_interval_seconds,
            max_active_executions=config.max_active_executions,
            max_recoveries_per_cycle=config.max_recoveries_per_cycle,
            max_consecutive_failures=config.max_consecutive_failures,
            maximum_backoff_seconds=config.maximum_backoff_seconds,
            idle_timeout_seconds=None,
        )
        result = WorkerHost(service).run(
            install_signal_handlers=False,
            should_stop=stop_requested.is_set,
            on_ready=lambda _snapshot: report_running(),
            on_shutdown_overdue=lambda _snapshot: report_stopping(),
            shutdown_timeout_seconds=config.shutdown_timeout_seconds,
        )
        return result.exit_code
    finally:
        # SCM stop is not complete until WorkerHost has crossed the worker's
        # stopped/can_exit barrier and the application runtime is closed.
        if result is None or result.snapshot.get("can_exit") is True:
            application.close()


def _token_has_enabled_sid(groups, expected_sid, enabled_attribute: int) -> bool:
    return any(
        sid == expected_sid and attributes & enabled_attribute
        for sid, attributes in groups
    )


try:
    import win32api
    import win32con
    import win32security
    import win32service
    import win32serviceutil
except ImportError:  # Allows importing and testing config on non-Windows hosts.
    win32api = None
    win32con = None
    win32security = None
    win32service = None
    win32serviceutil = None


if win32serviceutil is not None:
    class WindowsScmWorkerService(win32serviceutil.ServiceFramework):
        """SCM entry point; delegates all task work to WorkerService."""

        _svc_name_ = "FrankensteinWorker"
        _svc_display_name_ = "Frankenstein Worker"
        _svc_description_ = (
            "Runs the Frankenstein orchestration worker under its dedicated "
            "Windows service identity."
        )

        def __init__(self, args):
            super().__init__(args)
            self._stop_requested = threading.Event()
            self._status_lock = threading.Lock()
            self._checkpoint = 0

        def _report_pending(self, status: int) -> None:
            with self._status_lock:
                self._checkpoint += 1
                self.ReportServiceStatus(
                    status,
                    waitHint=60_000,
                    checkPoint=self._checkpoint,
                )

        def SvcStop(self):
            self._report_pending(win32service.SERVICE_STOP_PENDING)
            self._stop_requested.set()

        def SvcShutdown(self):
            self._report_pending(win32service.SERVICE_STOP_PENDING)
            self._stop_requested.set()

        def _verify_service_sid(self) -> None:
            expected_sid, _domain, _account_type = win32security.LookupAccountName(
                None, r"NT SERVICE\FrankensteinWorker"
            )
            token = win32security.OpenProcessToken(
                win32api.GetCurrentProcess(), win32con.TOKEN_QUERY
            )
            try:
                groups = win32security.GetTokenInformation(
                    token, win32security.TokenGroups
                )
                enabled = win32security.SE_GROUP_ENABLED
                if not _token_has_enabled_sid(groups, expected_sid, enabled):
                    raise RuntimeError(
                        "The FrankensteinWorker service SID is not enabled in the process token."
                    )
            finally:
                win32api.CloseHandle(token)

        def SvcDoRun(self):
            try:
                self._report_pending(win32service.SERVICE_START_PENDING)
                self._verify_service_sid()
                config = WindowsScmWorkerConfig.from_file()
                exit_code = _run_worker_service(
                    config,
                    stop_requested=self._stop_requested,
                    report_starting=lambda: self._report_pending(
                        win32service.SERVICE_START_PENDING
                    ),
                    report_running=lambda: self.ReportServiceStatus(
                        win32service.SERVICE_RUNNING
                    ),
                    report_stopping=lambda: self._report_pending(
                        win32service.SERVICE_STOP_PENDING
                    ),
                )
                if exit_code != 0:
                    raise RuntimeError("Worker host exited unsuccessfully.")
            except BaseException:
                # SCM receives a failed service exit; detailed exception data
                # is intentionally not copied into service-control metadata.
                self.ReportServiceStatus(
                    win32service.SERVICE_STOPPED,
                    win32ExitCode=win32service.ERROR_SERVICE_SPECIFIC_ERROR,
                    svcExitCode=1,
                )
                raise
            self.ReportServiceStatus(win32service.SERVICE_STOPPED)
else:
    class WindowsScmWorkerService:
        """Unavailable placeholder when the optional Windows extra is absent."""

        _svc_name_ = "FrankensteinWorker"

        def __init__(self, *args, **kwargs):
            raise RuntimeError(
                "The Windows SCM host requires the optional 'windows-service' extra."
            )


def main() -> None:
    # pywin32's generic HandleCommandLine installer defaults to LocalSystem.
    # Keep it unavailable until Frankenstein's explicit virtual-account
    # installer configures the service SID and protected machine-wide state.
    raise RuntimeError(
        "Direct SCM installation is disabled; use the administrator-approved "
        "Frankenstein service installer when available."
    )


if __name__ == "__main__":
    main()
