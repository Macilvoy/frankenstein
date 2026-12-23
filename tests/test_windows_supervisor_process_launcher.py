from __future__ import annotations

import os
import threading
import uuid

import pytest

from integrations.windows_supervisor_bootstrap import SupervisorBootstrapRequest
from integrations.windows_supervisor_bootstrap_transport import WindowsSupervisorBootstrapChannel
from integrations.windows_supervisor_process_launcher import (
    WindowsSupervisorLaunchError,
    WindowsSupervisorProcessLauncher,
)


class FakePipeApi:
    def __init__(self):
        self.closed = []
        self.writes = []
        self.queues = {10: bytearray(), 11: bytearray()}

    def create_pair(self):
        return 101, 102, 103, 104

    def write(self, handle, payload):
        self.writes.append((handle, payload))
        queue = self.queues[10 if handle in (2, 102) else 11]
        queue.extend(payload)
        return len(payload)

    def read(self, handle, size):
        queue = self.queues[10 if handle in (1, 101) else 11]
        count = min(size, len(queue))
        result = bytes(queue[:count])
        del queue[:count]
        return result

    def close(self, handle):
        self.closed.append(handle)


class FakeProcessBackend:
    def __init__(self, *, parent_pid=None, on_terminate=None):
        self.parent = os.getpid() if parent_pid is None else parent_pid
        self.on_terminate = on_terminate
        self.calls = []
        self.terminated = []
        self.closed = []

    def create_process(self, command, cwd, env, handles):
        self.calls.append((command, cwd, dict(env), handles))
        return 9001, 9002

    def parent_pid(self, process_handle):
        assert process_handle == 9001
        return self.parent

    def wait_process(self, process_handle, timeout_ms):
        assert process_handle == 9001
        return False

    def terminate(self, process_handle):
        self.terminated.append(process_handle)
        if self.on_terminate is not None:
            self.on_terminate()

    def close_process(self, process_handle):
        self.closed.append(process_handle)


def make_request(parent_pid=None):
    return SupervisorBootstrapRequest(
        nonce=str(uuid.uuid4()),
        parent_pid=os.getpid() if parent_pid is None else parent_pid,
        task_id="11111111-1111-4111-8111-111111111111",
        attempt_id="22222222-2222-4222-8222-222222222222",
        harness_id="hermes",
        worker_id="frankenstein-worker-01",
        root_id="worker-supervision-root",
        command=(r"C:\Tools\hermes.exe", "--version"),
        working_directory=r"C:\Projects\TrendScope",
        environment={"PATH": r"C:\Windows"},
        output_limit_bytes=1_000_000,
        redaction_profile="hermes-default",
        redaction_material={"token": "ephemeral"},
    )


def test_launcher_passes_only_supervisor_pipe_handles_and_no_payload_in_argv():
    pipes = FakePipeApi()
    backend = FakeProcessBackend()
    launcher = WindowsSupervisorProcessLauncher(backend=backend)
    parent, child = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)

    launched = launcher.launch(
        make_request(),
        supervisor_command=(r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"),
        working_directory=r"C:\Projects\frankenstein",
        environment={"PATH": r"C:\Python"},
        channel_factory=lambda: (parent, child),
    )

    command, cwd, env, inherited = backend.calls[0]
    assert command == [r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"]
    assert cwd == r"C:\Projects\frankenstein"
    assert inherited == (101, 104)
    assert env["FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE"] == "101"
    assert env["FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE"] == "104"
    assert "ephemeral" not in repr((command, env))
    assert sorted(pipes.closed) == [101, 104]
    assert launched.pid == 9002
    launched.close()
    assert sorted(pipes.closed) == [101, 102, 103, 104]
    assert backend.terminated == [9001]
    assert backend.closed == [9001]


def test_launcher_rejects_mismatched_os_parent_identity_and_terminates_child():
    pipes = FakePipeApi()
    backend = FakeProcessBackend(parent_pid=os.getpid() + 1)
    launcher = WindowsSupervisorProcessLauncher(backend=backend)
    parent, child = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)

    with pytest.raises(WindowsSupervisorLaunchError, match="parent-process identity"):
        launcher.launch(
            make_request(),
            supervisor_command=(r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"),
            working_directory=r"C:\Projects\frankenstein",
            environment={"PATH": r"C:\Python"},
            channel_factory=lambda: (parent, child),
        )
    assert backend.terminated == [9001]
    assert backend.closed == [9001]
    assert sorted(pipes.closed) == [101, 102, 103, 104]


def test_launcher_rejects_request_bound_to_another_parent_before_creating_process():
    backend = FakeProcessBackend()
    launcher = WindowsSupervisorProcessLauncher(backend=backend)
    with pytest.raises(WindowsSupervisorLaunchError, match="not this process"):
        launcher.launch(
            make_request(parent_pid=os.getpid() + 1),
            supervisor_command=(r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"),
            working_directory=r"C:\Projects\frankenstein",
            environment={"PATH": r"C:\Python"},
        )
    assert backend.calls == []


def test_launcher_accepts_only_nonce_and_pid_bound_ready_message():
    from integrations.windows_supervisor_bootstrap import SupervisorBootstrapReady

    pipes = FakePipeApi()
    backend = FakeProcessBackend()
    parent, child = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    launched = WindowsSupervisorProcessLauncher(backend=backend).launch(
        make_request(),
        supervisor_command=(r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"),
        working_directory=r"C:\Projects\frankenstein",
        environment={"PATH": r"C:\Python"},
        channel_factory=lambda: (parent, child),
    )
    launched.send_request()
    ready = SupervisorBootstrapReady(
        nonce=launched.request.nonce,
        supervisor_pid=launched.pid,
        execution_id=uuid.uuid4().hex,
        endpoint_id=uuid.uuid4().hex,
        capability=b"c" * 32,
    )
    # Model the detached child writing its readiness frame through the
    # inherited endpoint; the parent only retains its read end.
    child_writer = WindowsSupervisorBootstrapChannel(
        read_handle=101, write_handle=104, role="supervisor", api=pipes,
    )
    assert child_writer.receive_request() == launched.request
    child_writer.send_ready(ready)
    assert launched.receive_ready(timeout_seconds=1) == ready
    client = launched.create_client(api_factory=lambda: object())
    assert client.execution_id == ready.execution_id
    with pytest.raises(WindowsSupervisorLaunchError, match="unused readiness capability"):
        launched.create_client(api_factory=lambda: object())
    assert backend.terminated == []
    launched.close()
    assert backend.closed == [9001]


def test_launcher_terminates_supervisor_when_readiness_times_out():
    release = threading.Event()

    class BlockingPipeApi(FakePipeApi):
        def read(self, handle, size):
            release.wait(2)
            return b""

    pipes = BlockingPipeApi()
    backend = FakeProcessBackend(on_terminate=release.set)
    parent, child = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    launched = WindowsSupervisorProcessLauncher(backend=backend).launch(
        make_request(),
        supervisor_command=(r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"),
        working_directory=r"C:\Projects\frankenstein",
        environment={"PATH": r"C:\Python"},
        channel_factory=lambda: (parent, child),
    )
    launched.send_request()
    with pytest.raises(WindowsSupervisorLaunchError, match="timed out"):
        launched.receive_ready(timeout_seconds=0.01)
    assert backend.terminated == [9001]
    launched.close()
    assert backend.closed == [9001]


@pytest.mark.skipif(
    os.name != "nt" or os.environ.get("FRANKENSTEIN_RUN_WINDOWS_SUPERVISOR_BOOTSTRAP_TESTS") != "1",
    reason="opt-in native Windows detached bootstrap handle-transfer verification",
)
def test_opt_in_native_detached_process_inherits_only_bootstrap_handles_and_returns_ready():
    import sys
    import tempfile
    from pathlib import Path

    from integrations.windows_supervisor_bootstrap import SupervisorBootstrapReady

    request = make_request()
    repo_root = os.getcwd()
    with tempfile.TemporaryDirectory(prefix="frank-supervisor-bootstrap-") as temp_dir:
        script_path = Path(temp_dir) / "bootstrap_child.py"
        diagnostic_path = Path(temp_dir) / "bootstrap_child_error.txt"
        script_path.write_text(
            "import os, traceback\n"
            "try:\n"
            "    import sys, uuid\n"
            f"    sys.path.insert(0, {repo_root!r})\n"
            "    from types import SimpleNamespace\n"
            "    from integrations.windows_supervisor_entrypoint import run_supervisor_bootstrap\n"
            "    class Host:\n"
            "        execution_id = uuid.uuid4().hex\n"
            "        manifest = SimpleNamespace(endpoint_id=uuid.uuid4().hex)\n"
            "        bootstrap_capability = b\"c\" * 32\n"
            "        def run(self, *, on_ready):\n"
            "            on_ready()\n"
            "            return 0\n"
            "    run_supervisor_bootstrap(lifecycle_factory=lambda request: Host())\n"
            "except BaseException:\n"
            f"    open({str(diagnostic_path)!r}, 'w', encoding='utf-8').write(traceback.format_exc())\n"
            "    raise\n",
            encoding="utf-8",
        )
        launcher = WindowsSupervisorProcessLauncher()
        # A Windows venv's python.exe is a redirector that may start the base
        # interpreter as a second process. Launch the base executable directly
        # and explicitly expose this venv's packages so readiness PID is the
        # process created by CreateProcessW without losing test dependencies.
        base_executable = getattr(sys, "_base_executable", sys.executable)
        venv_root = Path(sys.executable).resolve().parent.parent
        site_packages = venv_root / "Lib" / "site-packages"
        child_environment = dict(os.environ)
        existing_pythonpath = child_environment.get("PYTHONPATH", "")
        child_environment["PYTHONPATH"] = os.pathsep.join(
            part for part in (str(site_packages), repo_root, existing_pythonpath) if part
        )
        launched = launcher.launch(
            request,
            supervisor_command=(base_executable, str(script_path)),
            working_directory=repo_root,
            environment=child_environment,
        )
        try:
            launched.send_request()
            try:
                ready = launched.receive_ready(timeout_seconds=15)
            except Exception as exc:
                diagnostic = (
                    diagnostic_path.read_text(encoding="utf-8")
                    if diagnostic_path.exists()
                    else "<child exited without writing a Python traceback>"
                )
                raise AssertionError(
                    f"Detached supervisor failed before readiness: {diagnostic}"
                ) from exc
            assert isinstance(ready, SupervisorBootstrapReady)
            assert ready.nonce == request.nonce
            assert ready.supervisor_pid == launched.pid
        finally:
            launched.close()


def test_launcher_reports_native_exit_code_when_child_closes_request_pipe():
    class BrokenRequestPipeApi(FakePipeApi):
        def write(self, handle, payload):
            raise OSError(109, "broken pipe")

    class ExitedProcessBackend(FakeProcessBackend):
        def wait_process(self, process_handle, timeout_ms):
            return True

        def exit_code(self, process_handle):
            return 17

    pipes = BrokenRequestPipeApi()
    backend = ExitedProcessBackend()
    parent, child = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    launched = WindowsSupervisorProcessLauncher(backend=backend).launch(
        make_request(),
        supervisor_command=(r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"),
        working_directory=r"C:\Projects\frankenstein",
        environment={"PATH": r"C:\Python"},
        channel_factory=lambda: (parent, child),
    )
    with pytest.raises(WindowsSupervisorLaunchError, match=r"exit_code=17"):
        launched.send_request()
    launched.close()
    assert backend.terminated == [9001]
    assert backend.closed == [9001]


def test_launcher_reports_child_still_alive_after_broken_bootstrap_pipe():
    class BrokenRequestPipeApi(FakePipeApi):
        def write(self, handle, payload):
            raise OSError(109, "broken pipe")

    class StillRunningProcessBackend(FakeProcessBackend):
        def __init__(self):
            super().__init__()
            self.waits = []

        def wait_process(self, process_handle, timeout_ms):
            self.waits.append(timeout_ms)
            return False

    pipes = BrokenRequestPipeApi()
    backend = StillRunningProcessBackend()
    parent, child = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    launched = WindowsSupervisorProcessLauncher(backend=backend).launch(
        make_request(),
        supervisor_command=(r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"),
        working_directory=r"C:\Projects\frankenstein",
        environment={"PATH": r"C:\Python"},
        channel_factory=lambda: (parent, child),
    )
    with pytest.raises(WindowsSupervisorLaunchError, match="remained alive after the 1500ms diagnostic wait"):
        launched.send_request()
    assert backend.waits == [1500]
    launched.close()



def test_launcher_surfaces_bounded_child_startup_error_after_request_pipe_closes():
    class BrokenRequestPipeApi(FakePipeApi):
        def write(self, handle, payload):
            if handle == 102:
                raise OSError(109, "broken request pipe")
            return super().write(handle, payload)

    class ExitedProcessBackend(FakeProcessBackend):
        def wait_process(self, process_handle, timeout_ms):
            return True

        def exit_code(self, process_handle):
            return 1

    pipes = BrokenRequestPipeApi()
    backend = ExitedProcessBackend()
    parent, child = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    launched = WindowsSupervisorProcessLauncher(backend=backend).launch(
        make_request(),
        supervisor_command=(r"C:\Python\python.exe", "-m", "integrations.windows_supervisor_entrypoint"),
        working_directory=r"C:\Projects\frankenstein",
        environment={"PATH": r"C:\Python"},
        channel_factory=lambda: (parent, child),
    )
    # launch() closes the parent's copy of the inherited child handles after
    # CreateProcessW. Model the child process with a fresh endpoint over those
    # same native handles; the original parent-side wrapper is intentionally
    # unusable after ownership has transferred.
    child_writer = WindowsSupervisorBootstrapChannel(
        read_handle=101, write_handle=104, role="supervisor", api=pipes,
    )
    child_writer.send_startup_error("FileNotFoundError", "Trusted deployment config was not found.")
    with pytest.raises(
        WindowsSupervisorLaunchError,
        match="FileNotFoundError: Trusted deployment config was not found",
    ):
        launched.send_request()
    launched.close()
    child_writer.close()
    assert backend.terminated == [9001]
    assert backend.closed == [9001]
