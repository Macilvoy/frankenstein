"""Windows Task Scheduler integration for same-user worker supervision.

Tasks use the current user's interactive logon token. No password is requested
or stored, and scheduled startup still enters the normal Frankenstein worker
CLI, policy checks, status lease, and graceful-shutdown lifecycle.
"""
from __future__ import annotations

import csv
import hashlib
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
    TASK_FOLDER = r"\Frankenstein\Workers"
    DESCRIPTION_PREFIX = "Managed by Frankenstein worker integration; "

    def __init__(
        self,
        worker_id: str,
        *,
        policy_path: str | Path,
        executable: str | Path | None = None,
        working_directory: str | Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess] | None = None,
    ) -> None:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("worker_id must be non-empty")
        self.worker_id = worker_id
        self.policy_path = Path(policy_path).resolve()
        self.working_directory = Path(working_directory or Path.cwd()).resolve()
        self._runner = runner or subprocess.run
        digest = hashlib.sha256(worker_id.encode("utf-8")).hexdigest()[:24]
        self.task_name = f"\\Frankenstein-Worker-{digest}"
        if executable is None:
            invoked = Path(sys.argv[0])
            if invoked.stem.casefold() == "frank":
                self.executable = invoked.resolve()
                self.arguments = [
                    "worker", "run", "--worker-id", worker_id,
                    "--authorization-policy", str(self.policy_path),
                ]
            else:
                self.executable = Path(sys.executable).resolve()
                self.arguments = [
                    "-m", "core.cli", "worker", "run", "--worker-id", worker_id,
                    "--authorization-policy", str(self.policy_path),
                ]
        else:
            self.executable = Path(executable).resolve()
            self.arguments = [
                "worker", "run", "--worker-id", worker_id,
                "--authorization-policy", str(self.policy_path),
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

        root = ET.Element(f"{{{ns}}}Task", {"version": "1.4"})
        registration = tag(root, "RegistrationInfo")
        tag(registration, "Description", self.DESCRIPTION_PREFIX + self.worker_id)
        sid = self._current_user_sid()
        triggers = tag(root, "Triggers")
        logon = tag(triggers, "LogonTrigger")
        tag(logon, "Enabled", "true")
        tag(logon, "UserId", sid)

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
        restart = tag(settings, "RestartOnFailure")
        tag(restart, "Interval", "PT1M")
        tag(restart, "Count", "3")
        actions = tag(root, "Actions")
        actions.set("Context", "Author")
        action = tag(actions, "Exec")
        tag(action, "Command", str(self.executable))
        tag(action, "Arguments", subprocess.list2cmdline(self.arguments))
        tag(action, "WorkingDirectory", str(self.working_directory))
        return ET.tostring(root, encoding="utf-8", xml_declaration=True)

    def _query_definition(self) -> str | None:
        result = self._run(["/Query", "/TN", self.task_name, "/XML"], check=False)
        if result.returncode != 0:
            return None
        return result.stdout

    def install(self) -> None:
        """Register/update only a task already owned by this integration."""
        self._require_windows()
        existing = self._query_definition()
        if existing:
            try:
                root = ET.fromstring(existing)
                ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
                description = root.findtext("t:RegistrationInfo/t:Description", namespaces=ns) or ""
            except ET.ParseError as exc:
                raise TaskSchedulerError("Existing scheduled task definition is invalid.") from exc
            if description != self.DESCRIPTION_PREFIX + self.worker_id:
                raise TaskSchedulerError(
                    "A task already occupies this worker identity but is not owned by Frankenstein."
                )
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

    def start(self) -> None:
        """Start the registered task now; the logon trigger remains enabled."""
        if self._query_definition() is None:
            raise TaskSchedulerError("Worker scheduled task is not installed.")
        self._run(["/Run", "/TN", self.task_name])

    def status(self) -> str:
        """Return Task Scheduler's verbose status text without locale assumptions."""
        result = self._run(["/Query", "/TN", self.task_name, "/FO", "LIST", "/V"], check=False)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise TaskSchedulerError(f"Worker scheduled task is unavailable: {detail}")
        return result.stdout.strip()

    def uninstall(self) -> None:
        """Remove an owned task only after its worker process has exited."""
        self._require_windows()
        existing = self._query_definition()
        if existing is None:
            return
        try:
            root = ET.fromstring(existing)
            ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            description = root.findtext("t:RegistrationInfo/t:Description", namespaces=ns) or ""
        except ET.ParseError as exc:
            raise TaskSchedulerError("Existing scheduled task definition is invalid.") from exc
        if description != self.DESCRIPTION_PREFIX + self.worker_id:
            raise TaskSchedulerError("Refusing to remove a scheduled task not owned by Frankenstein.")
        from integrations.worker_status import WorkerStatusStore
        record = WorkerStatusStore.read(self.worker_id)
        if record is not None and record.get("process_alive"):
            raise TaskSchedulerError(
                "Worker is still running; request graceful shutdown and retry uninstall after it stops."
            )
        self._run(["/Delete", "/TN", self.task_name, "/F"])
