from __future__ import annotations

import os
import sys

import pytest

from integrations.windows_appcontainer_child import (
    WindowsAppContainerChildError,
    WindowsAppContainerChildProcess,
)
from integrations.windows_appcontainer_runtime_access import (
    WindowsAppContainerRuntimeAccessError,
)


class FakeProfile:
    name = "frankenstein-" + "a" * 32
    package_sid = "S-1-15-2-123-456"

    def __init__(self, events, local_app_data_path=None):
        self.events = events
        self.local_app_data_path = local_app_data_path

    def close(self):
        self.events.append("profile-close")


class FakeChild:
    pid = 42
    job_handle = 77
    stdout = object()
    stderr = object()
    resumed = False

    def __init__(self, events):
        self.events = events

    def close(self):
        self.events.append("child-close")

    def resume(self):
        self.events.append("resume")

    def poll_exit_code(self):
        return None

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        return 0

    def cancel(self):
        return 0


def test_appcontainer_child_passes_package_sid_and_deletes_profile_after_child():
    events = []
    profile = FakeProfile(events)
    child = FakeChild(events)
    calls = {}

    def profile_factory(execution_id):
        calls["execution_id"] = execution_id
        return profile

    def child_factory(command, *, cwd, environment, appcontainer_sid):
        calls["child"] = (command, cwd, dict(environment), appcontainer_sid)
        return child

    wrapped = WindowsAppContainerChildProcess.create_suspended(
        ["harness.exe"], cwd="C:/work", environment={"A": "B"},
        execution_id="a" * 32,
        profile_factory=profile_factory, child_factory=child_factory,
    )
    assert wrapped.pid == 42
    assert wrapped.job_handle == 77
    assert wrapped.package_sid == profile.package_sid
    assert calls["execution_id"] == "a" * 32
    assert calls["child"][3] == profile.package_sid
    wrapped.resume()
    wrapped.close()
    wrapped.close()
    assert events == ["resume", "child-close", "profile-close"]


def test_profile_is_closed_if_child_creation_fails():
    events = []
    profile = FakeProfile(events)

    def fail_child(*args, **kwargs):
        raise OSError("create failed")

    try:
        WindowsAppContainerChildProcess.create_suspended(
            ["harness.exe"], cwd="C:/work", environment={},
            execution_id="a" * 32,
            profile_factory=lambda _execution_id: profile,
            child_factory=fail_child,
        )
    except OSError as exc:
        assert str(exc) == "create failed"
    else:
        raise AssertionError("expected child creation failure")
    assert events == ["profile-close"]


def test_profile_is_retained_when_child_teardown_is_uncertain():
    events = []
    profile = FakeProfile(events)

    class UncertainChild(FakeChild):
        def close(self):
            events.append("child-close")
            raise OSError("job close uncertain")

    wrapped = WindowsAppContainerChildProcess(profile, UncertainChild(events))
    try:
        wrapped.close()
    except OSError:
        pass
    else:
        raise AssertionError("expected teardown failure")
    assert events == ["child-close"]


_NATIVE_APPCONTAINER = (
    os.name == "nt"
    and os.environ.get("FRANKENSTEIN_RUN_APPCONTAINER_ACCEPTANCE") == "1"
)


@pytest.mark.skipif(
    not _NATIVE_APPCONTAINER,
    reason="requires explicit target-Windows AppContainer acceptance opt-in",
)
def test_native_harness_child_receives_appcontainer_token(tmp_path):
    import os

    source = (
        "import ctypes; "
        "k=ctypes.WinDLL('kernel32',use_last_error=True); "
        "a=ctypes.WinDLL('advapi32',use_last_error=True); "
        "token=ctypes.c_void_p(); "
        "assert a.OpenProcessToken(k.GetCurrentProcess(),8,ctypes.byref(token)); "
        "value=ctypes.c_ulong(); returned=ctypes.c_ulong(); "
        "assert a.GetTokenInformation(token,29,ctypes.byref(value),4,ctypes.byref(returned)); "
        "print('IS_APPCONTAINER='+str(value.value),flush=True); "
        "k.CloseHandle(token)"
    )
    child = WindowsAppContainerChildProcess.create_suspended(
        [sys.executable, "-c", source],
        cwd=tmp_path,
        environment=os.environ.copy(),
        execution_id="e" * 32,
    )
    try:
        child.resume()
        assert child.wait(15) == 0
        output = child.stdout.read().decode("utf-8", errors="replace")
        assert "IS_APPCONTAINER=1" in output
    finally:
        child.close()



def test_task_appcontainer_child_uses_private_persistent_local_storage(tmp_path):
    events = []
    local_app_data = tmp_path / "package-local-state"
    profile = FakeProfile(events, str(local_app_data))
    child = FakeChild(events)
    calls = {}

    def task_profile_factory(task_id):
        calls["task_id"] = task_id
        return profile

    def child_factory(command, *, cwd, environment, appcontainer_sid):
        calls["environment"] = dict(environment)
        return child

    wrapped = WindowsAppContainerChildProcess.create_suspended(
        ["harness.exe"],
        cwd=tmp_path,
        environment={"PATH": "C:\\Windows"},
        execution_id="a" * 32,
        task_id="task-123",
        task_profile_factory=task_profile_factory,
        child_factory=child_factory,
    )

    assert calls["task_id"] == "task-123"
    assert wrapped.package_sid == profile.package_sid
    assert calls["environment"]["LOCALAPPDATA"] == str(local_app_data)
    assert calls["environment"]["APPDATA"] == str(local_app_data / "Roaming")
    assert calls["environment"]["USERPROFILE"] == str(local_app_data)
    assert calls["environment"]["HOME"] == str(local_app_data)
    assert calls["environment"]["TEMP"] == str(local_app_data / "Temp")
    assert calls["environment"]["TMP"] == str(local_app_data / "Temp")
    assert calls["environment"]["FRANKENSTEIN_TASK_ID"] == "task-123"
    assert calls["environment"]["FRANKENSTEIN_HARNESS_STATE_ROOT"] == str(
        local_app_data / "Frankenstein" / "harness-state"
    )
    assert (local_app_data / "Temp").is_dir()
    assert (local_app_data / "Roaming").is_dir()
    assert (local_app_data / "Frankenstein" / "harness-state").is_dir()

    wrapped.close()
    assert events == ["child-close", "profile-close"]



def test_runtime_access_is_opened_before_child_and_revoked_after_child(tmp_path):
    events = []
    profile = FakeProfile(events, str(tmp_path / "package-local-state"))
    child = FakeChild(events)

    class RuntimeAccess:
        def open(self):
            events.append("runtime-open")

        def close(self):
            events.append("runtime-close")

    wrapped = WindowsAppContainerChildProcess.create_suspended(
        ["wrapper.exe"],
        cwd=tmp_path,
        environment={},
        execution_id="b" * 32,
        task_id="task-runtime",
        task_profile_factory=lambda _task_id: profile,
        child_factory=lambda *_args, **_kwargs: (
            events.append("child-create") or child
        ),
        runtime_access_factory=lambda sid: (
            events.append("runtime-factory:" + sid) or RuntimeAccess()
        ),
    )

    assert events[:3] == [
        "runtime-factory:" + profile.package_sid,
        "runtime-open",
        "child-create",
    ]
    wrapped.close()
    assert events[-3:] == ["child-close", "runtime-close", "profile-close"]



def test_child_creation_and_acl_cleanup_failures_report_safe_primary_reason(tmp_path):
    events = []
    profile = FakeProfile(events)

    class FailedRuntimeAccess:
        def open(self):
            events.append("runtime-open")

        def close(self):
            events.append("runtime-close")
            raise WindowsAppContainerRuntimeAccessError(
                "One or more temporary runtime ACL grants remain."
            )

    def fail_child(*args, **kwargs):
        raise OSError(5, "CreateProcessW failed", r"C:\\private\\runtime.exe")

    with pytest.raises(WindowsAppContainerChildError) as exc:
        WindowsAppContainerChildProcess.create_suspended(
            ["wrapper.exe"],
            cwd=tmp_path,
            environment={},
            execution_id="c" * 32,
            profile_factory=lambda _execution_id: profile,
            child_factory=fail_child,
            runtime_access_factory=lambda _sid: FailedRuntimeAccess(),
        )

    message = str(exc.value)
    assert "CreateProcessW" in message
    assert "runtime access cleanup also failed" in message
    assert "temporary runtime ACL grants remain" in message
    assert "private" not in message
    assert "runtime.exe" not in message
    assert events == ["runtime-open", "runtime-close"]
