"""Windows Task Scheduler integration for same-user worker supervision.

Tasks use the current user's interactive logon token. No password is requested
or stored, and scheduled startup still enters the normal Frankenstein worker
CLI, policy checks, status lease, and graceful-shutdown lifecycle.
"""
from __future__ import annotations

import csv
import hashlib
from datetime import datetime, timedelta, timezone
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Callable, Sequence


class TaskSchedulerError(RuntimeError):
    """Task Scheduler operation failed or encountered an unsafe task."""


class WindowsTaskScheduler:
    DESCRIPTION_PREFIX = "Managed by Frankenstein worker integration; "

    def __init__(
        self,
        worker_id: str,
        *,
        policy_path: str | Path,
        executable: str | Path | None = None,
        working_directory: str | Path | None = None,
        supervisor_options: Sequence[str] = (),
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        self.worker_id = worker_id
        self.policy_path = Path(policy_path).resolve()
        self.working_directory = Path(working_directory or Path.cwd()).resolve()
        if isinstance(supervisor_options, (str, bytes)) or not isinstance(supervisor_options, Sequence) or any(
            not isinstance(item, str) or not item or "\x00" in item
            for item in supervisor_options
        ):
            raise ValueError("supervisor_options must be a sequence of non-empty strings")
        self.supervisor_options = tuple(supervisor_options)
        self._runner = runner or subprocess.run
        digest = hashlib.sha256(worker_id.encode("utf-8")).hexdigest()[:24]
        self.ownership_description = self.DESCRIPTION_PREFIX + digest
        self.task_name = f"\\Frankenstein-Worker-{digest}"
        if executable is None:
            invoked = Path(sys.argv[0])
            if invoked.stem.casefold() == "frank":
                self.executable = invoked.resolve()
                self.arguments = [
                    "worker", "run", "--worker-id", worker_id, "--persistent",
                    "--authorization-policy", str(self.policy_path),
                    *self.supervisor_options,
                ]
            else:
                self.executable = Path(sys.executable).resolve()
                self.arguments = [
                    "-m", "core.cli", "worker", "run", "--worker-id", worker_id, "--persistent",
                    "--authorization-policy", str(self.policy_path),
                    *self.supervisor_options,
                ]
        else:
            self.executable = Path(executable).resolve()
            self.arguments = [
                "worker", "run", "--worker-id", worker_id, "--persistent",
                "--authorization-policy", str(self.policy_path),
                *self.supervisor_options,
            ]

    @staticmethod
    def _require_windows() -> None:
        if os.name != "nt":
            raise TaskSchedulerError("Windows Task Scheduler is available only on Windows.")

    def _run(self, arguments: Sequence[str], *, check: bool = True) -> subprocess.CompletedProcess:
        self._require_windows()
        try:
            result = self._runner(
                ["schtasks.exe", *arguments],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except OSError as exc:
            raise TaskSchedulerError("Cannot launch schtasks.exe.") from exc
        if check and result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise TaskSchedulerError(
                f"Task Scheduler command failed (exit {result.returncode}): {detail}"
            )
        return result

    def _current_user_sid(self) -> str:
        try:
            result = self._runner(
                ["whoami.exe", "/user", "/fo", "csv", "/nh"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except OSError as exc:
            raise TaskSchedulerError("Cannot identify the current Windows user.") from exc
        if result.returncode != 0:
            raise TaskSchedulerError("Cannot identify the current Windows user SID.")
        try:
            row = next(csv.reader([result.stdout.strip()]))
            sid = row[-1].strip()
        except (StopIteration, csv.Error, IndexError) as exc:
            raise TaskSchedulerError("Windows returned an invalid user SID.") from exc
        if not sid.startswith("S-1-") or len(sid) > 184:
            raise TaskSchedulerError("Windows returned an invalid user SID.")
        return sid

    def _task_xml(self) -> bytes:
        ns = "http://schemas.microsoft.com/windows/2004/02/mit/task"
        ET.register_namespace("", ns)

        def tag(parent: ET.Element, name: str, value: str | None = None) -> ET.Element:
            element = ET.SubElement(parent, f"{{{ns}}}{name}")
            if value is not None:
                element.text = value
            return element

        root = ET.Element(f"{{{ns}}}Task", {"version": "1.3"})
        registration = tag(root, "RegistrationInfo")
        tag(registration, "Description", self.ownership_description)
        sid = self._current_user_sid()
        triggers = tag(root, "Triggers")
        logon = tag(triggers, "LogonTrigger")
        tag(logon, "Enabled", "true")
        tag(logon, "UserId", sid)

        # Task Scheduler's RestartOnFailure only retries failures to meet
        # start conditions or launch an action; it does not supervise an
        # action that starts and later crashes. A repeating time trigger is
        # the watchdog: IgnoreNew prevents overlap while the worker is alive.
        watchdog = tag(triggers, "TimeTrigger")
        tag(watchdog, "StartBoundary", (datetime.now(timezone.utc) + timedelta(minutes=1)).replace(microsecond=0).isoformat())
        tag(watchdog, "Enabled", "true")
        repetition = tag(watchdog, "Repetition")
        tag(repetition, "Interval", "PT1M")
        tag(repetition, "Duration", "P3650D")

        principals = tag(root, "Principals")
        principal = tag(principals, "Principal")
        principal.set("id", "Author")
        tag(principal, "UserId", sid)
        tag(principal, "LogonType", "InteractiveToken")
        tag(principal, "RunLevel", "LeastPrivilege")

        settings = tag(root, "Settings")
        tag(settings, "MultipleInstancesPolicy", "IgnoreNew")
        tag(settings, "DisallowStartIfOnBatteries", "false")
        tag(settings, "StopIfGoingOnBatteries", "false")
        tag(settings, "AllowHardTerminate", "false")
        tag(settings, "StartWhenAvailable", "true")
        tag(settings, "AllowStartOnDemand", "true")
        tag(settings, "Enabled", "true")
        tag(settings, "Hidden", "false")
        tag(settings, "ExecutionTimeLimit", "PT0S")
        actions = tag(root, "Actions")
        actions.set("Context", "Author")
        action = tag(actions, "Exec")
        tag(action, "Command", str(self.executable))
        tag(action, "Arguments", subprocess.list2cmdline(self.arguments))
        tag(action, "WorkingDirectory", str(self.working_directory))
        return ET.tostring(root, encoding="utf-16", xml_declaration=True)

    def _query_definition(self) -> str | None:
        result = self._run(["/Query", "/TN", self.task_name, "/XML"], check=False)
        if result.returncode != 0:
            return None
        return result.stdout

    def _owned_definition(self) -> str | None:
        existing = self._query_definition()
        if existing is None:
            return None
        try:
            root = ET.fromstring(existing)
            ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            description = root.findtext("t:RegistrationInfo/t:Description", namespaces=ns) or ""
        except ET.ParseError as exc:
            raise TaskSchedulerError("Existing scheduled task definition is invalid.") from exc
        if description != self.ownership_description:
            raise TaskSchedulerError(
                "A task already occupies this worker identity but is not owned by Frankenstein."
            )
        return existing

    def install(self) -> None:
        """Register/update only a task already owned by this integration."""
        self._require_windows()
        self._owned_definition()
        if not self.working_directory.is_dir():
            raise TaskSchedulerError(
                f"Worker working directory does not exist: {self.working_directory}"
            )
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", suffix=".xml", prefix="frank-worker-", delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                stream.write(self._task_xml())
                stream.flush()
                os.fsync(stream.fileno())
            self._run(["/Create", "/TN", self.task_name, "/XML", str(temporary_path), "/F"])
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def enable(self) -> bool:
        """Enable watchdog/logon triggers; return False if not installed."""
        if self._owned_definition() is None:
            return False
        self._run(["/Change", "/TN", self.task_name, "/ENABLE"])
        return True

    def disable(self) -> bool:
        """Disable future triggers without terminating a running worker."""
        if self._owned_definition() is None:
            return False
        self._run(["/Change", "/TN", self.task_name, "/DISABLE"])
        return True

    def start(self) -> None:
        """Enable the installed watchdog and request an immediate launch."""
        if not self.enable():
            raise TaskSchedulerError("Worker scheduled task is not installed.")
        self._run(["/Run", "/TN", self.task_name])

    def status(self) -> str:
        """Return Task Scheduler's verbose status text without locale assumptions."""
        if self._owned_definition() is None:
            raise TaskSchedulerError("Worker scheduled task is not installed.")
        result = self._run(["/Query", "/TN", self.task_name, "/FO", "LIST", "/V"], check=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise TaskSchedulerError(f"Worker scheduled task is unavailable: {detail}")
        return result.stdout.strip()

    def uninstall(self) -> None:
        """Remove an owned task only after its worker process has exited."""
        self._require_windows()
        if self._owned_definition() is None:
            return
        from integrations.worker_status import WorkerStatusStore
        record = WorkerStatusStore.read(self.worker_id)
        if record is not None and record.get("process_alive"):
            raise TaskSchedulerError(
                "Worker is still running; request graceful shutdown and retry uninstall after it stops."
            )
        self._run(["/Delete", "/TN", self.task_name, "/F"])
