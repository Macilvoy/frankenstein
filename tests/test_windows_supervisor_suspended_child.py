from __future__ import annotations

import io
import os
import subprocess
import sys
import threading
import time

import pytest

from integrations.windows_supervisor_suspended_child import (
    WindowsSuspendedChildError,
    WindowsSuspendedChildProcess,
)


class FakeBackend:
    def __init__(self):
        self.events = []
        self.exit_code = None

    def create_suspended(self, command, cwd, env, *, appcontainer_sid=None):
        self.events.append(("create_suspended", tuple(command), cwd, dict(env), appcontainer_sid))
        return (11, 12, 13, 14, 15, 321)

    def open_read_handle(self, handle):
        self.events.append(("open_read", handle))
        return io.BytesIO()

    def abort_creation(self, resources):
        self.events.append(("abort", resources))

    def resume(self, thread):
        self.events.append(("resume", thread))

    def poll(self, process):
        self.events.append(("poll", process))
        return self.exit_code

    def wait(self, process, timeout):
        self.events.append(("wait", process, timeout))
        if self.exit_code is None:
            self.exit_code = 0
        return self.exit_code

    def terminate(self, process):
        self.events.append(("terminate", process))
        self.exit_code = 1

    def close_job(self, job):
        self.events.append(("close_job", job))
        self.exit_code = 1

    def close_handle(self, handle):
        self.events.append(("close_handle", handle))


def test_creation_is_suspended_until_explicit_resume_and_job_is_owned():
    backend = FakeBackend()
    child = WindowsSuspendedChildProcess.create_suspended(
        ["harness.exe", "--flag"], cwd=r"C:\work",
        environment={"PATH": r"C:\bin"}, backend=backend,
    )
    assert child.pid == 321
    assert child.job_handle == 13
    assert child.resumed is False
    assert [event[0] for event in backend.events] == [
        "create_suspended", "open_read", "open_read"
    ]
    child.resume()
    assert child.resumed is True
    assert backend.events[-1] == ("resume", 12)
    child.close()
    assert ("close_job", 13) in backend.events
    assert child.exit_code == 1


def test_appcontainer_sid_is_forwarded_to_native_child_creation():
    backend = FakeBackend()
    child = WindowsSuspendedChildProcess.create_suspended(
        ["harness.exe"], cwd=r"C:\work", environment={},
        appcontainer_sid="S-1-15-2-123-456", backend=backend,
    )
    assert backend.events[0][-1] == "S-1-15-2-123-456"
    assert child.job_handle == 13
    child.close()


@pytest.mark.parametrize("sid", ["S-1-5-21-1", "not-a-sid", "", 123])
def test_invalid_appcontainer_sid_is_rejected_before_child_creation(sid):
    backend = FakeBackend()
    with pytest.raises(ValueError, match="package SID"):
        WindowsSuspendedChildProcess.create_suspended(
            ["harness.exe"], cwd=r"C:\work", environment={},
            appcontainer_sid=sid, backend=backend,
        )
    assert backend.events == []


def test_child_can_be_resumed_only_once():
    backend = FakeBackend()
    child = WindowsSuspendedChildProcess.create_suspended(
        ["harness.exe"], cwd=r"C:\work", environment={}, backend=backend
    )
    child.resume()
    with pytest.raises(WindowsSuspendedChildError, match="only once"):
        child.resume()
    child.close()


def test_resume_failure_terminates_child_before_propagating():
    class FailedResume(FakeBackend):
        def resume(self, thread):
            self.events.append(("resume", thread))
            raise OSError("resume failed")

    backend = FailedResume()
    child = WindowsSuspendedChildProcess.create_suspended(
        ["harness.exe"], cwd=r"C:\work", environment={}, backend=backend
    )
    with pytest.raises(WindowsSuspendedChildError, match="Could not resume"):
        child.resume()
    assert ("terminate", 11) in backend.events
    child.close()


def test_close_job_precedes_wait_and_handle_release():
    backend = FakeBackend()
    child = WindowsSuspendedChildProcess.create_suspended(
        ["harness.exe"], cwd=r"C:\work", environment={}, backend=backend
    )
    child.close()
    names = [event[0] for event in backend.events]
    assert names.index("close_job") < names.index("wait")
    assert names.index("wait") < names.index("close_handle")


def test_local_free_is_bound_from_kernel32_not_advapi32(monkeypatch):
    from integrations import windows_supervisor_suspended_child as module

    class NativeFunction:
        def __init__(self):
            self.argtypes = None
            self.restype = None

        def __call__(self, *_args):
            return 1

    class NativeLibrary:
        def __init__(self, names):
            for name in names:
                setattr(self, name, NativeFunction())

    kernel_names = (
        "CreateJobObjectW", "SetInformationJobObject", "AssignProcessToJobObject",
        "CreatePipe", "CreateFileW", "SetHandleInformation",
        "InitializeProcThreadAttributeList", "UpdateProcThreadAttribute",
        "CreateProcessW", "ResumeThread", "GetExitCodeProcess",
        "WaitForSingleObject", "TerminateProcess", "CloseHandle",
        "DeleteProcThreadAttributeList", "OpenProcess", "GetStdHandle", "LocalFree",
    )
    kernel = NativeLibrary(kernel_names)
    advapi = NativeLibrary(("ConvertStringSidToSidW",))
    monkeypatch.setattr(module.os, "name", "nt")
    monkeypatch.setattr(module.ctypes, "WinDLL",
                        lambda name, **_kwargs: kernel if name == "kernel32" else advapi)

    backend = module._WindowsSuspendedChildBackend()

    assert backend.k.LocalFree.argtypes == [module.ctypes.c_void_p]
    assert backend.k.LocalFree.restype is module.ctypes.c_void_p
    assert not hasattr(backend.a, "LocalFree")


_NATIVE = os.name == "nt" and os.environ.get("FRANKENSTEIN_RUN_WINDOWS_SUPERVISION_ROOT_TESTS") == "1"


@pytest.mark.skipif(not _NATIVE, reason="requires explicit native Windows supervisor test opt-in")
def test_native_child_does_not_execute_until_resumed(tmp_path):
    child = WindowsSuspendedChildProcess.create_suspended(
        [sys.executable, "-c", "import sys; print('RESUMED', flush=True)"],
        cwd=tmp_path, environment=os.environ.copy(),
    )
    output = []
    received = threading.Event()

    def read_line():
        output.append(child.stdout.readline())
        received.set()

    reader = threading.Thread(target=read_line, daemon=True)
    try:
        reader.start()
        assert not received.wait(0.2), "child executed before its primary thread was resumed"
        child.resume()
        assert received.wait(5), "resumed child did not produce output"
        assert output == [b"RESUMED\r\n"]
        assert child.wait(5) == 0
    finally:
        child.close()
        reader.join(timeout=1)


@pytest.mark.skipif(not _NATIVE, reason="requires explicit native Windows supervisor test opt-in")
def test_native_job_close_terminates_live_child(tmp_path):
    child = WindowsSuspendedChildProcess.create_suspended(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=tmp_path, environment=os.environ.copy(),
    )
    child.resume()
    try:
        time.sleep(0.1)
        assert child.poll_exit_code() is None
    finally:
        child.close()
    assert child.exit_code is not None
