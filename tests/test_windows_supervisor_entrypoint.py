from __future__ import annotations

import os
import uuid

import pytest

from integrations.windows_supervisor_bootstrap import SupervisorBootstrapRequest
from integrations.windows_supervisor_bootstrap_transport import WindowsSupervisorBootstrapChannel
from integrations.windows_supervisor_entrypoint import (
    WindowsSupervisorEntrypointError,
    run_supervisor_bootstrap,
)


class FakePipeApi:
    def __init__(self):
        self.queues = {10: bytearray(), 11: bytearray()}
        self.closed = []

    def create_pair(self):
        return 1, 2, 3, 4

    def write(self, handle, payload):
        queue = self.queues[10 if handle == 2 else 11]
        count = min(7, len(payload))
        queue.extend(payload[:count])
        return count

    def read(self, handle, size):
        queue = self.queues[10 if handle == 1 else 11]
        count = min(size, 5, len(queue))
        result = bytes(queue[:count])
        del queue[:count]
        return result

    def close(self, handle):
        self.closed.append(handle)


class FakeProcessApi:
    def __init__(self):
        self.cleared = []

    def clear_inherit(self, handle):
        self.cleared.append(handle)

    def parent_pid(self):
        return self.parent


class FakeLifecycle:
    def __init__(self, request):
        self.execution_id = uuid.uuid4().hex
        self.manifest = type("Manifest", (), {"endpoint_id": uuid.uuid4().hex})()
        self.bootstrap_capability = b"c" * 32
        self.request = request
        self.ready_published = False

    def run(self, *, on_ready):
        assert self.request.parent_pid == os.getpid()
        on_ready()
        self.ready_published = True
        return "finished"


def make_request():
    return SupervisorBootstrapRequest(
        nonce=str(uuid.uuid4()),
        parent_pid=os.getpid(),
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


def test_entrypoint_consumes_inherited_request_and_publishes_ready_from_lifecycle_barrier():
    pipes = FakePipeApi()
    parent, _unused = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    request = make_request()
    parent.send_request(request)
    env = {
        "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "1",
        "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE": "4",
        "PATH": r"C:\Windows",
    }
    process_api = FakeProcessApi()
    created = []

    def factory(received):
        assert received == request
        lifecycle = FakeLifecycle(received)
        created.append(lifecycle)
        return lifecycle

    result = run_supervisor_bootstrap(
        lifecycle_factory=factory,
        environ=env,
        process_api=process_api,
        pipe_api=pipes,
    )

    assert result == "finished"
    assert created[0].ready_published
    assert process_api.cleared == [1, 4]
    assert "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE" not in env
    assert "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE" not in env
    assert sorted(pipes.closed) == [1, 4]
    # Parent can authenticate the nonce-bound acknowledgement from its side.
    ready = parent.receive_ready(expected_nonce=request.nonce)
    assert ready.supervisor_pid == os.getpid()
    assert ready.execution_id == created[0].execution_id
    assert ready.endpoint_id == created[0].manifest.endpoint_id
    assert ready.capability == created[0].bootstrap_capability


def test_entrypoint_rejects_missing_handle_and_removes_bootstrap_environment():
    env = {"FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "01"}
    with pytest.raises(WindowsSupervisorEntrypointError, match="invalid"):
        run_supervisor_bootstrap(
            lifecycle_factory=lambda _request: None,
            environ=env,
            process_api=FakeProcessApi(),
            pipe_api=FakePipeApi(),
        )
    assert env == {}


def test_entrypoint_requires_lifecycle_to_publish_readiness():
    pipes = FakePipeApi()
    parent, _unused = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    request = make_request()
    parent.send_request(request)

    class NoReadyLifecycle(FakeLifecycle):
        def run(self, *, on_ready):
            return "not-ready"

    with pytest.raises(WindowsSupervisorEntrypointError, match="without publishing"):
        run_supervisor_bootstrap(
            lifecycle_factory=lambda value: NoReadyLifecycle(value),
            environ={
                "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "1",
                "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE": "4",
            },
            process_api=FakeProcessApi(),
            pipe_api=pipes,
        )
    assert sorted(pipes.closed) == [1, 4]


def test_entrypoint_closes_a_valid_handle_when_the_other_environment_value_is_missing():
    pipes = FakePipeApi()
    env = {"FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "7"}
    with pytest.raises(WindowsSupervisorEntrypointError, match="WRITE_HANDLE"):
        run_supervisor_bootstrap(
            lifecycle_factory=lambda _request: None,
            environ=env,
            process_api=FakeProcessApi(),
            pipe_api=pipes,
        )
    assert pipes.closed == [7]
    assert env == {}

def test_installed_entrypoint_loads_config_with_explicit_trust_anchors(monkeypatch, tmp_path):
    import integrations.windows_supervisor_deployment as deployment_module
    from integrations.windows_acl_handles import WindowsDirectoryIdentity
    from integrations.windows_supervisor_entrypoint import main

    deployment = object()
    captured = {}

    def load(path, **kwargs):
        captured["path"] = path
        captured["trust"] = kwargs
        return deployment

    def run(**kwargs):
        captured["run"] = kwargs

    monkeypatch.setattr(deployment_module, "load_trusted_deployment_config", load)
    monkeypatch.setattr(deployment_module, "run_installed_supervisor_bootstrap", run)

    config_path = tmp_path / "supervisor.json"
    database_root = tmp_path / "database"
    result = main([
        "--deployment-config", str(config_path),
        "--database-config-root", str(database_root),
        "--trusted-directory-volume-serial", "123",
        "--trusted-directory-file-index", "456",
        "--trusted-directory-dacl-sddl", "D:P(A;;FA;;;SY)",
        "--trusted-file-dacl-sddl", "D:P(A;;FA;;;SY)",
        "--enable-local-model-inference",
    ])

    assert result == 0
    assert captured["path"] == str(config_path)
    assert captured["trust"]["trusted_directory_identity"] == WindowsDirectoryIdentity(123, 456)
    assert captured["run"] == {
        "deployment": deployment,
        "database_config_root": str(database_root),
        "database_schema": None,
        "enable_local_model_inference": True,
    }




def test_installed_entrypoint_reports_trust_config_failure_before_bootstrap(monkeypatch, tmp_path):
    import integrations.windows_supervisor_deployment as deployment_module
    import integrations.windows_supervisor_entrypoint as entrypoint_module
    from integrations.windows_supervisor_entrypoint import main

    diagnostic_errors = []

    def fail_load(*_args, **_kwargs):
        raise RuntimeError("trusted config validation failed")

    def capture_diagnostic(exc, *, environment=None):
        diagnostic_errors.append((exc, dict(environment or {})))

    monkeypatch.setattr(deployment_module, "load_trusted_deployment_config", fail_load)
    monkeypatch.setattr(entrypoint_module, "_send_prebootstrap_error", capture_diagnostic)
    config_path = tmp_path / "supervisor.json"
    database_root = tmp_path / "database"

    with pytest.raises(RuntimeError, match="trusted config validation failed"):
        main([
            "--deployment-config", str(config_path),
            "--database-config-root", str(database_root),
            "--trusted-directory-volume-serial", "123",
            "--trusted-directory-file-index", "456",
            "--trusted-directory-dacl-sddl", "D:P(A;;FA;;;SY)",
            "--trusted-file-dacl-sddl", "D:P(A;;FA;;;SY)",
        ])

    assert len(diagnostic_errors) == 1
    assert isinstance(diagnostic_errors[0][0], RuntimeError)
    assert diagnostic_errors[0][1] == {
        entrypoint_module._READ_HANDLE_ENV: "",
        entrypoint_module._WRITE_HANDLE_ENV: "",
    }



def test_entrypoint_reports_lifecycle_startup_failure_before_closing_response_pipe():
    pipes = FakePipeApi()
    parent, _unused = WindowsSupervisorBootstrapChannel.create_pair(api=pipes)
    request = make_request()
    parent.send_request(request)

    def fail_factory(_request):
        raise RuntimeError("trusted root reopen failed")

    with pytest.raises(RuntimeError, match="trusted root reopen failed"):
        run_supervisor_bootstrap(
            lifecycle_factory=fail_factory,
            environ={
                "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE": "1",
                "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE": "4",
            },
            process_api=FakeProcessApi(),
            pipe_api=pipes,
        )

    with pytest.raises(
        Exception,
        match="Supervisor startup failed: RuntimeError: trusted root reopen failed",
    ):
        parent.receive_ready(expected_nonce=request.nonce)
