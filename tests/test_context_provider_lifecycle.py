from __future__ import annotations

import json
import queue
import subprocess
from pathlib import Path
from types import SimpleNamespace
from core.application import ApplicationRuntime
from core.context.engine import ContextEngine
from core.context.hindsight import (
    HindsightMemoryConfig,
    HindsightMemoryProvider,
    HindsightProviderError,
)
from core.context.openwiki import OpenWikiKnowledgeProvider


class _LifecycleProvider:
    def __init__(self, message="ready"):
        self.message = message
        self.started = 0
        self.closed = 0

    def start(self):
        self.started += 1
        return self.message

    def close(self):
        self.closed += 1


def test_context_engine_starts_and_closes_session_providers():
    memory = _LifecycleProvider("memory ready")
    knowledge = _LifecycleProvider("knowledge ready")
    engine = ContextEngine(memory_provider=memory, knowledge_provider=knowledge)

    assert engine.start() == ("memory ready", "knowledge ready")
    assert memory.started == knowledge.started == 1

    engine.close()
    assert memory.closed == knowledge.closed == 1


def test_hindsight_local_model_url_requires_a_parsed_loopback_origin():
    import pytest

    invalid_urls = (
        "http://127.0.0.1:8888@attacker.example/v1",
        "http://127.0.0.1:8888.attacker.example/v1",
        "http://localhost:8888@attacker.example/v1",
        "http://attacker.example/v1",
        "https://127.0.0.1:8888/v1",
        "http://127.0.0.1:8888/v1?redirect=https://attacker.example",
        "http://127.0.0.1:8888/v1#fragment",
        "http://127.0.0.1:8888/other",
    )
    for url in invalid_urls:
        with pytest.raises(ValueError, match="loopback OpenAI-compatible"):
            HindsightMemoryProvider(
                HindsightMemoryConfig(),
                local_model_base_url=url,
            )


def test_hindsight_local_model_url_accepts_loopback_ipv4_ipv6_and_localhost():
    for url, expected_host, expected_port in (
        ("http://127.0.0.1:8888/v1", "127.0.0.1", 8888),
        ("http://localhost:9000/v1", "127.0.0.1", 9000),
        ("http://localhost/v1", "127.0.0.1", 80),
        ("http://[::1]:8888/v1", "::1", 8888),
    ):
        provider = HindsightMemoryProvider(
            HindsightMemoryConfig(),
            local_model_base_url=url,
        )
        assert provider.local_model_discovery.host == expected_host
        assert provider.local_model_discovery.port == expected_port


def test_hindsight_reuses_healthy_user_owned_endpoint_without_owning_it(monkeypatch):
    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(),
        reuse_existing_endpoint=True,
    )
    monkeypatch.setattr(provider, "_ready", lambda **kwargs: True)

    assert "reused" in provider.start()
    provider.close()
    assert provider._process is None


def test_hindsight_does_not_discover_ambient_executable_by_default(monkeypatch):
    monkeypatch.setattr(
        "core.context.hindsight.shutil.which",
        lambda _name: "C:/another-project/Scripts/hindsight-api.exe",
    )
    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(),
    )

    assert provider.executable is None


def test_hindsight_does_not_adopt_an_unconfigured_healthy_listener(monkeypatch):
    monkeypatch.setattr("core.context.hindsight.shutil.which", lambda _name: None)
    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(),
        discover_executable_from_path=False,
        reuse_existing_endpoint=False,
    )
    monkeypatch.setattr(provider, "_ready", lambda **kwargs: True)

    diagnostic = provider.start()

    assert "hindsight-api was not found" in diagnostic
    assert provider._process is None


def test_hindsight_missing_executable_is_diagnostic_not_startup_failure(monkeypatch):
    monkeypatch.setattr("core.context.hindsight.shutil.which", lambda _name: None)
    provider = HindsightMemoryProvider(HindsightMemoryConfig())
    monkeypatch.setattr(provider, "_ready", lambda **kwargs: False)

    diagnostic = provider.start()

    assert "hindsight-api was not found" in diagnostic
    assert provider._process is None


def test_hindsight_does_not_accept_ready_port_after_managed_child_exits(
    monkeypatch, tmp_path
):
    class ExitedProcess:
        returncode = 1

        def poll(self):
            return self.returncode

    process = ExitedProcess()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(
        "core.context.hindsight.subprocess.Popen",
        lambda *_args, **_kwargs: process,
    )
    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(),
        executable="C:/owned/Scripts/hindsight-api.exe",
        discover_executable_from_path=False,
        reuse_existing_endpoint=False,
    )
    # Simulate an unrelated healthy listener already answering on the port.
    monkeypatch.setattr(provider, "_ready", lambda **_kwargs: True)

    try:
        provider.start()
    except HindsightProviderError as exc:
        assert "exited during startup (exit code 1)" in str(exc)
    else:
        raise AssertionError("A dead managed child must not adopt an unrelated listener.")

    assert provider._process is None



def test_hindsight_startup_failure_points_to_captured_child_output(monkeypatch, tmp_path):
    class ExitedProcess:
        returncode = 7

        def poll(self):
            return self.returncode

    def fake_popen(_args, **kwargs):
        kwargs["stdout"].write(b"LLM API key is required\\n")
        return ExitedProcess()

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setattr(
        "core.context.hindsight.subprocess.Popen",
        fake_popen,
    )
    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(),
        executable="C:/owned/Scripts/hindsight-api.exe",
        reuse_existing_endpoint=False,
    )

    try:
        provider.start()
    except HindsightProviderError as exc:
        message = str(exc)
    else:
        raise AssertionError("A failed child must surface its startup failure.")

    log_path = tmp_path / "Frankenstein" / "logs" / "hindsight-api.log"
    assert str(log_path) in message
    assert "exit code 7" in message
    assert log_path.read_text(encoding="utf-8") == "LLM API key is required\\n"
    assert provider._log_handle is None


def test_hindsight_starts_and_stops_only_its_own_process(monkeypatch, tmp_path):
    state = {"started": False, "terminated": False, "popen_calls": 0}

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Process:
        returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            state["terminated"] = True
            self.returncode = 0

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def kill(self):
            self.returncode = -9

    process = Process()

    def fake_popen(args, **kwargs):
        assert args[1:] == ["--host", "127.0.0.1", "--port", "8890"]
        assert Path(kwargs["env"]["USERPROFILE"]) == (
            tmp_path / "Frankenstein" / "data" / "hindsight" / "profile"
        )
        assert Path(kwargs["env"]["PG0_HOME"]) == (
            tmp_path / "Frankenstein" / "data" / "hindsight" / "pg0"
        )
        data_root = tmp_path / "Frankenstein" / "data" / "hindsight"
        assert kwargs["cwd"] == data_root / "work"
        assert kwargs["env"]["PYTHON_DOTENV_DISABLED"] == "true"
        assert kwargs["env"]["HINDSIGHT_API_DATABASE_BACKEND"] == "postgresql"
        assert kwargs["env"]["HINDSIGHT_API_DATABASE_URL"] == "pg0"
        assert "HINDSIGHT_API_READ_DATABASE_URL" not in kwargs["env"]
        assert "HINDSIGHT_API_MIGRATION_DATABASE_URL" not in kwargs["env"]
        assert "HINDSIGHT_API_DATABASE_CONNECT_HOOK" not in kwargs["env"]
        assert kwargs["env"]["HINDSIGHT_API_LLM_PROVIDER"] == "openai"
        assert kwargs["env"]["HINDSIGHT_API_LLM_BASE_URL"] == "http://127.0.0.1:49994/v1"
        assert kwargs["stdout"] is not subprocess.DEVNULL
        assert kwargs["stderr"] is subprocess.STDOUT
        kwargs["stdout"].write(b"Hindsight startup diagnostics test output\\n")
        state["popen_calls"] += 1
        state["started"] = True
        return process

    def fake_urlopen(_url, timeout=None):
        if state["started"]:
            return Response()
        raise OSError("not running")

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_URL", "postgresql://other-project/db")
    monkeypatch.setenv("HINDSIGHT_API_READ_DATABASE_URL", "postgresql://replica/db")
    monkeypatch.setenv("HINDSIGHT_API_MIGRATION_DATABASE_URL", "postgresql://migration/db")
    monkeypatch.setenv("HINDSIGHT_API_DATABASE_CONNECT_HOOK", "other.module:connect")
    monkeypatch.setenv("HINDSIGHT_API_LLM_PROVIDER", "openai")
    monkeypatch.setenv("HINDSIGHT_API_LLM_BASE_URL", "http://127.0.0.1:49994/v1")
    monkeypatch.setattr("core.context.hindsight.urlopen", fake_urlopen)
    monkeypatch.setattr("core.context.hindsight.subprocess.Popen", fake_popen)

    provider = HindsightMemoryProvider(
        HindsightMemoryConfig(),
        executable="C:/owned/Scripts/hindsight-api.exe",
        reuse_existing_endpoint=False,
    )
    assert "Frankenstein-managed" in provider.start()
    assert "Frankenstein-managed" in provider.start()
    assert state["popen_calls"] == 1
    provider.close()

    assert state["terminated"] is True
    assert provider._process is None
    assert provider._log_handle is None
    log_path = tmp_path / "Frankenstein" / "logs" / "hindsight-api.log"
    assert log_path.read_bytes() == b"Hindsight startup diagnostics test output\\n"


def test_openwiki_reuses_one_bridge_process_for_multiple_requests(monkeypatch, tmp_path):
    output = queue.Queue()
    output.put(json.dumps({"status": "ready"}) + "\n")
    calls = []

    class Stdout:
        def __iter__(self):
            return self

        def __next__(self):
            line = output.get()
            if line is None:
                raise StopIteration
            return line

        def close(self):
            output.put(None)

    class Stdin:
        def write(self, _line):
            output.put(json.dumps({"status": "ok", "records": []}) + "\n")

        def flush(self):
            pass

        def close(self):
            output.put(None)

    class Process:
        stdin = Stdin()
        stdout = Stdout()
        returncode = None

        def poll(self):
            return self.returncode

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = -9

    def fake_popen(*_args, **_kwargs):
        calls.append(True)
        return Process()

    package = tmp_path / "openwiki"
    module = package / "dist" / "integrations" / "core" / "retrieval-tools.js"
    module.parent.mkdir(parents=True)
    module.write_text("export {};\n", encoding="utf-8")
    monkeypatch.setattr("core.context.openwiki.subprocess.Popen", fake_popen)

    provider = OpenWikiKnowledgeProvider(
        node_executable="node",
        package_root=package,
    )
    provider.start()
    provider.start()
    assert provider._request({"query": "first"})["records"] == []
    assert provider._request({"query": "second"})["records"] == []
    provider.close()

    assert len(calls) == 1
    assert provider._process is None


def test_context_provider_startup_exception_does_not_block_worker_creation():
    calls = []

    class BrokenContext:
        def start(self):
            calls.append("start")
            raise RuntimeError("private provider configuration")

        def close(self):
            pass

    class Worker:
        def claim_and_dispatch(self):
            return None

        def recover_next_execution(self):
            return None

        def poll(self):
            return None

        def request_shutdown(self):
            return None

        def shutdown_snapshot(self):
            return {}

        def health_snapshot(self):
            return {}

    application = ApplicationRuntime(
        environment=SimpleNamespace(services=object()),
        context=BrokenContext(),
    )
    worker = Worker()
    application.create_harness_worker = lambda **_kwargs: worker

    service = application.create_worker_service(worker_id="worker-context-start")

    assert service is not None
    assert calls == ["start"]
    assert application._context_providers_started is True
    assert application.diagnostics == [
        "Context Engine provider startup unavailable: RuntimeError."
    ]


def test_application_starts_context_providers_only_when_requested():
    provider = _LifecycleProvider()
    context = SimpleNamespace(start=lambda: (provider.start(),))
    application = ApplicationRuntime(
        environment=SimpleNamespace(services=object()),
        context=context,
    )

    application.start_required_services()
    assert provider.started == 0

    application._start_context_providers()
    application._start_context_providers()
    assert provider.started == 1


def test_project_task_preparation_starts_context_providers_before_recall(monkeypatch):
    from core.application import ApplicationRuntime

    provider = _LifecycleProvider("memory provider ready")
    context = SimpleNamespace(
        start=lambda: (provider.start(),),
        memory_provider=None,
    )
    application = ApplicationRuntime(
        environment=SimpleNamespace(services=object()),
        context=context,
        orchestration=object(),
        harness_registry=object(),
    )
    application._build_context_result = lambda *_args, **_kwargs: object()
    monkeypatch.setattr("core.application.replace", lambda result, **_kwargs: result)

    coordinator = application.create_task_preparation_coordinator(
        analyzer=SimpleNamespace(analyze=lambda _request: None),
        routing_profiles=[],
        roles=[],
    )
    task = SimpleNamespace(
        id="task-project-context",
        request=SimpleNamespace(
            project_id="frankenstein",
            checkout_id=None,
            request="Validate project memory retrieval.",
            task_resources=(),
        ),
    )

    coordinator._project_context_builder(task)
    coordinator._project_context_builder(task)

    assert provider.started == 1
    assert application.diagnostics == ["memory provider ready"]


def test_hindsight_is_an_explicitly_installed_optional_integration():
    from core.environment.integrations import DEFAULT_INTEGRATION_REGISTRY

    spec = DEFAULT_INTEGRATION_REGISTRY.get("hindsight")

    assert spec.optional is True
    assert spec.default_install is False
    assert spec.activation_mode == "background_service"
    assert spec.dependencies[0].identifier == "hindsight-api"
    assert spec.dependencies[0].distribution == "hindsight-api"
