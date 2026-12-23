from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from integrations.windows_task_scheduler import TaskSchedulerError, WindowsTaskScheduler


NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
SID = "S-1-5-21-111111111-222222222-333333333-1001"


def _owned_xml(worker_id: str) -> str:
    return (
        '<?xml version="1.0"?>'
        '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
        '<RegistrationInfo><Description>'
        + WindowsTaskScheduler.DESCRIPTION_PREFIX + hashlib.sha256(worker_id.encode('utf-8')).hexdigest()[:24]
        + '</Description></RegistrationInfo></Task>'
    )


def _manager(tmp_path: Path, runner, worker_id="worker-test"):
    policy = tmp_path / "task-policy.json"
    policy.write_text("{}", encoding="utf-8")
    return WindowsTaskScheduler(
        worker_id,
        policy_path=policy,
        executable=tmp_path / "frank.exe",
        working_directory=tmp_path,
        runner=runner,
    )


def test_task_xml_uses_current_interactive_user_and_repeating_watchdog(tmp_path):
    def runner(command, **kwargs):
        assert command[0] == "whoami.exe"
        return CompletedProcess(command, 0, f'"USER","{SID}"\n', "")

    manager = _manager(tmp_path, runner)
    task_xml = manager._task_xml()
    assert task_xml.startswith(b"\xff\xfe") or task_xml.startswith(b"\xfe\xff")
    assert "encoding=" in task_xml.decode("utf-16").split("?>", 1)[0]
    assert "utf-16" in task_xml.decode("utf-16").split("?>", 1)[0]
    root = ET.fromstring(task_xml)
    assert root.attrib["version"] == "1.3"
    assert [element.tag.rsplit("}", 1)[-1] for element in root] == [
        "RegistrationInfo", "Triggers", "Principals", "Settings", "Actions",
    ]
    principal = root.find("t:Principals/t:Principal", NS)
    assert principal.findtext("t:UserId", namespaces=NS) == SID
    assert principal.findtext("t:LogonType", namespaces=NS) == "InteractiveToken"
    assert principal.findtext("t:RunLevel", namespaces=NS) == "LeastPrivilege"
    assert root.find("t:Triggers/t:LogonTrigger", NS) is not None
    watchdog = root.find("t:Triggers/t:TimeTrigger", NS)
    assert watchdog is not None
    assert watchdog.findtext("t:Enabled", namespaces=NS) == "true"
    assert watchdog.findtext("t:Repetition/t:Interval", namespaces=NS) == "PT1M"
    assert watchdog.findtext("t:Repetition/t:Duration", namespaces=NS) == "P3650D"
    settings = root.find("t:Settings", NS)
    assert settings.findtext("t:MultipleInstancesPolicy", namespaces=NS) == "IgnoreNew"
    assert settings.findtext("t:AllowHardTerminate", namespaces=NS) == "false"
    assert settings.findtext("t:ExecutionTimeLimit", namespaces=NS) == "PT0S"
    assert settings.find("t:RestartOnFailure", NS) is None
    action = root.find("t:Actions/t:Exec", NS)
    assert root.find("t:Actions", NS).attrib["Context"] == "Author"
    assert action.findtext("t:Command", namespaces=NS) == str(manager.executable)
    arguments = action.findtext("t:Arguments", namespaces=NS)
    assert "--worker-id worker-test" in arguments
    assert "--persistent" in arguments
    assert "--authorization-policy" in arguments
    assert "password" not in ET.tostring(root, encoding="unicode").casefold()


def test_install_registers_xml_for_owned_task_and_uses_no_password(tmp_path, monkeypatch):
    calls = []
    sid_calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if command[0] == "whoami.exe":
            sid_calls.append(True)
            return CompletedProcess(command, 0, f'"USER","{SID}"\n', "")
        if "/Query" in command:
            return CompletedProcess(command, 1, "", "not found")
        if "/Create" in command:
            xml_path = Path(command[command.index("/XML") + 1])
            xml = ET.parse(xml_path).getroot()
            assert xml.findtext("t:Principals/t:Principal/t:LogonType", namespaces=NS) == "InteractiveToken"
            return CompletedProcess(command, 0, "SUCCESS", "")
        raise AssertionError(command)

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(lambda: None))
    manager = _manager(tmp_path, runner)
    manager.install()
    assert any("/Create" in call for call in calls)
    assert len(sid_calls) == 1
    assert all("password" not in " ".join(call).casefold() for call in calls)


def test_install_refuses_to_overwrite_unowned_task(tmp_path, monkeypatch):
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if "/Query" in command:
            return CompletedProcess(
                command, 0,
                '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
                '<RegistrationInfo><Description>Owned by another app</Description>'
                '</RegistrationInfo></Task>',
                "",
            )
        raise AssertionError("must not overwrite an unowned task")

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(lambda: None))
    manager = _manager(tmp_path, runner)
    with pytest.raises(TaskSchedulerError, match="not owned by Frankenstein"):
        manager.install()
    assert not any("/Create" in call for call in calls)


def test_uninstall_refuses_while_worker_process_is_alive(tmp_path, monkeypatch):
    from integrations.worker_status import WorkerStatusStore

    def runner(command, **kwargs):
        if "/Query" in command:
            return CompletedProcess(command, 0, _owned_xml("worker-test"), "")
        raise AssertionError("must not delete a running worker task")

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(lambda: None))
    monkeypatch.setattr(
        WorkerStatusStore, "read",
        classmethod(lambda cls, worker_id, directory=None: {"process_alive": True}),
    )
    manager = _manager(tmp_path, runner)
    with pytest.raises(TaskSchedulerError, match="still running"):
        manager.uninstall()


def test_uninstall_deletes_owned_task_after_worker_exit(tmp_path, monkeypatch):
    from integrations.worker_status import WorkerStatusStore

    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if "/Query" in command:
            return CompletedProcess(command, 0, _owned_xml("worker-test"), "")
        if "/Delete" in command:
            return CompletedProcess(command, 0, "SUCCESS", "")
        raise AssertionError(command)

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(lambda: None))
    monkeypatch.setattr(
        WorkerStatusStore, "read",
        classmethod(lambda cls, worker_id, directory=None: {"process_alive": False}),
    )
    manager = _manager(tmp_path, runner)
    manager.uninstall()
    assert any("/Delete" in call for call in calls)


def test_scheduler_operations_are_windows_only(tmp_path, monkeypatch):
    manager = _manager(tmp_path, lambda *args, **kwargs: pytest.fail("runner must not be called"))

    def reject_non_windows():
        raise TaskSchedulerError("Windows Task Scheduler is available only on Windows.")

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(reject_non_windows))
    with pytest.raises(TaskSchedulerError, match="only on Windows"):
        manager.start()



def test_start_and_status_refuse_unowned_scheduled_task(tmp_path, monkeypatch):
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if "/Query" in command:
            return CompletedProcess(
                command, 0,
                '<Task xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">'
                '<RegistrationInfo><Description>foreign task</Description>'
                '</RegistrationInfo></Task>',
                "",
            )
        raise AssertionError("must not operate on a foreign task")

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(lambda: None))
    manager = _manager(tmp_path, runner)
    with pytest.raises(TaskSchedulerError, match="not owned by Frankenstein"):
        manager.start()
    with pytest.raises(TaskSchedulerError, match="not owned by Frankenstein"):
        manager.status()
    assert len(calls) == 2



def test_start_enables_watchdog_before_running_task(tmp_path, monkeypatch):
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if "/Query" in command:
            return CompletedProcess(command, 0, _owned_xml("worker-test"), "")
        return CompletedProcess(command, 0, "SUCCESS", "")

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(lambda: None))
    manager = _manager(tmp_path, runner)
    manager.start()
    assert any("/ENABLE" in call for call in calls)
    enable_index = next(i for i, call in enumerate(calls) if "/ENABLE" in call)
    run_index = next(i for i, call in enumerate(calls) if "/Run" in call)
    assert enable_index < run_index


def test_disable_disables_only_owned_task(tmp_path, monkeypatch):
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if "/Query" in command:
            return CompletedProcess(command, 0, _owned_xml("worker-test"), "")
        return CompletedProcess(command, 0, "SUCCESS", "")

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(lambda: None))
    manager = _manager(tmp_path, runner)
    assert manager.disable() is True
    assert any("/DISABLE" in call for call in calls)


def test_disable_missing_task_is_noop(tmp_path, monkeypatch):
    def runner(command, **kwargs):
        return CompletedProcess(command, 1, "", "not found")

    monkeypatch.setattr(WindowsTaskScheduler, "_require_windows", staticmethod(lambda: None))
    manager = _manager(tmp_path, runner)
    assert manager.disable() is False

def test_task_xml_preserves_explicit_supervisor_deployment_arguments(tmp_path):
    policy = tmp_path / "task-policy.json"
    policy.write_text("{}", encoding="utf-8")
    options = (
        "--supervisor-deployment-config", str(tmp_path / "supervisor.json"),
        "--supervisor-root-id", "root-a",
        "--supervisor-trusted-directory-volume-serial", "123",
        "--supervisor-trusted-directory-file-index", "456",
        "--supervisor-trusted-directory-dacl-sddl", "D:P(A;;FA;;;SY)",
        "--supervisor-trusted-file-dacl-sddl", "D:P(A;;FA;;;SY)",
    )
    manager = WindowsTaskScheduler(
        "worker-test",
        policy_path=policy,
        executable=tmp_path / "frank.exe",
        working_directory=tmp_path,
        supervisor_options=options,
        runner=lambda command, **kwargs: CompletedProcess(command, 0, f'"USER","{SID}"\\n', ""),
    )

    root = ET.fromstring(manager._task_xml())
    arguments = root.findtext("t:Actions/t:Exec/t:Arguments", namespaces=NS)
    assert "--supervisor-deployment-config" in arguments
    assert "--supervisor-root-id root-a" in arguments
    assert "--supervisor-trusted-directory-volume-serial 123" in arguments
    assert "--supervisor-trusted-directory-file-index 456" in arguments
    assert "--supervisor-trusted-directory-dacl-sddl" in arguments
    assert "--supervisor-trusted-file-dacl-sddl" in arguments

