from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

from integrations import windows_inference_harness_wrapper as wrapper


class _FakePipeClient:
    def __init__(self, pipe_name):
        self.pipe_name = pipe_name


class _FakeBridge:
    instances = []

    def __init__(self, *, client, token):
        self.client = client
        self.token = token
        self.base_url = "http://127.0.0.1:43210/v1"
        self.started = False
        self.closed = False
        self.instances.append(self)

    def start(self):
        self.started = True
        return self

    def close(self):
        self.closed = True


def test_build_harness_environment_strips_transport_secrets_and_keeps_user_values():
    source = {
        "PATH": "C:\\Windows",
        "FRANKENSTEIN_INFERENCE_PIPE": r"\\.\pipe\frankenstein-inference-abc",
        "FRANKENSTEIN_INFERENCE_HTTP_TOKEN": "t" * 48,
        "OPENAI_API_KEY": "unrelated-provider-key",
    }

    result = wrapper.build_harness_environment(
        source,
        base_url="http://127.0.0.1:43210/v1",
        token="t" * 48,
    )

    assert result["PATH"] == "C:\\Windows"
    assert result["OPENAI_API_KEY"] == "unrelated-provider-key"
    assert result["FRANKENSTEIN_LOCAL_MODEL_BASE_URL"] == "http://127.0.0.1:43210/v1"
    assert result["FRANKENSTEIN_LOCAL_MODEL_API_KEY"] == "t" * 48
    assert "FRANKENSTEIN_INFERENCE_PIPE" not in result
    assert "FRANKENSTEIN_INFERENCE_HTTP_TOKEN" not in result
    assert source["FRANKENSTEIN_INFERENCE_HTTP_TOKEN"] == "t" * 48


@pytest.mark.parametrize("harness_id", ["hermes", "omp"])
def test_wrapper_hosts_bridge_and_launches_harness_with_private_credential_free_config(
    tmp_path,
    monkeypatch,
    harness_id,
):
    _FakeBridge.instances.clear()
    monkeypatch.setattr(wrapper, "WindowsInferencePipeClient", _FakePipeClient)
    monkeypatch.setattr(wrapper, "WindowsInferenceHttpBridge", _FakeBridge)
    output_path = tmp_path / "child-environment.json"
    source = {
        key: value for key, value in os.environ.items()
        if key.upper() in {
            "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP",
            "LOCALAPPDATA", "APPDATA", "PROGRAMDATA", "USERPROFILE",
            "PATHEXT", "COMSPEC",
        }
    }
    monkeypatch.chdir(tmp_path)
    local_app_data = tmp_path / "appcontainer-local"
    local_app_data.mkdir()
    state_root = local_app_data / "Frankenstein" / "harness-state"
    state_root.mkdir(parents=True)
    source.update({
        "LOCALAPPDATA": str(local_app_data),
        "FRANKENSTEIN_INFERENCE_PIPE": r"\\.\pipe\frankenstein-inference-abc",
        "FRANKENSTEIN_INFERENCE_HTTP_TOKEN": "z" * 48,
        "FRANKENSTEIN_HARNESS_ID": harness_id,
        "FRANKENSTEIN_TASK_ID": "task-wrapper-test",
        "FRANKENSTEIN_HARNESS_STATE_ROOT": str(state_root),
        "FRANKENSTEIN_LOCAL_MODEL_ID": "local/Qwen4-32B",
        "FRANKENSTEIN_LOCAL_MODEL_CONTEXT_WINDOW": "32768",
        "FRANKENSTEIN_LOCAL_MODEL_MAX_OUTPUT_TOKENS": "8192",
        "CAPTURE_PATH": str(output_path),
    })
    child_code = (
        "import json,os,pathlib; "
        "root=os.environ.get('HERMES_HOME') or os.environ['PI_CODING_AGENT_DIR']; "
        "name='config.yaml' if 'HERMES_HOME' in os.environ else 'models.yml'; "
        "config=pathlib.Path(root,name) if name=='config.yaml' else pathlib.Path(root,name); "
        "pathlib.Path(os.environ['CAPTURE_PATH']).write_text(json.dumps({"
        "'environment':dict(os.environ),'config':config.read_text()}))"
    )

    result = wrapper.run_wrapped_harness(
        [sys.executable, "-c", child_code],
        environment=source,
    )

    assert result == 0
    captured = json.loads(output_path.read_text(encoding="utf-8"))
    environment = captured["environment"]
    config = captured["config"]
    assert environment["FRANKENSTEIN_LOCAL_MODEL_BASE_URL"] == "http://127.0.0.1:43210/v1"
    assert environment["FRANKENSTEIN_LOCAL_MODEL_API_KEY"] == "z" * 48
    assert "FRANKENSTEIN_INFERENCE_PIPE" not in environment
    assert "FRANKENSTEIN_INFERENCE_HTTP_TOKEN" not in environment
    assert "z" * 48 not in config
    assert "http://127.0.0.1:43210/v1" in config
    assert "local/Qwen4-32B" in config
    assert "32768" in config
    if harness_id == "omp":
        assert "8192" in config
    else:
        assert "8192" not in config
    assert "FRANKENSTEIN_LOCAL_MODEL_ID" not in environment
    assert "FRANKENSTEIN_LOCAL_MODEL_CONTEXT_WINDOW" not in environment
    assert "FRANKENSTEIN_LOCAL_MODEL_MAX_OUTPUT_TOKENS" not in environment
    if harness_id == "hermes":
        config_root = environment["HERMES_HOME"]
        assert 'provider: "custom"' in config
        assert 'api_key: "${FRANKENSTEIN_LOCAL_MODEL_API_KEY}"' in config
    else:
        config_root = environment["PI_CODING_AGENT_DIR"]
        assert "api: \"openai-completions\"" in config
        assert "apiKey: FRANKENSTEIN_LOCAL_MODEL_API_KEY" in config
    expected_profile = (
        local_app_data / "Frankenstein" / "harness-state" / harness_id
        / hashlib.sha256(b"task-wrapper-test").hexdigest()[:32]
    )
    if harness_id == "omp":
        expected_profile = expected_profile / "omp-agent"
    assert Path(config_root) == expected_profile
    assert Path(config_root).exists()
    bridge = _FakeBridge.instances[-1]
    assert bridge.started is True
    assert bridge.closed is True
    assert bridge.client.pipe_name == source["FRANKENSTEIN_INFERENCE_PIPE"]


@pytest.mark.parametrize("harness_id", ["hermes", "omp"])
def test_private_harness_config_refreshes_existing_task_overlay(tmp_path, harness_id):
    trusted_root = tmp_path / "harness-state"
    trusted_root.mkdir()
    config_root = trusted_root / harness_id / "task-hash"

    wrapper.build_private_harness_config(
        config_root,
        trusted_root=trusted_root,
        harness_id=harness_id,
        base_url="http://127.0.0.1:43210/v1",
        model_id="model/first",
        context_window=65536,
        max_output_tokens=8192,
    )
    wrapper.build_private_harness_config(
        config_root,
        trusted_root=trusted_root,
        harness_id=harness_id,
        base_url="http://127.0.0.1:54321/v1",
        model_id="model/second",
        context_window=32768,
        max_output_tokens=4096,
    )

    config_path = (
        config_root / "config.yaml"
        if harness_id == "hermes"
        else config_root / "omp-agent" / "models.yml"
    )
    content = config_path.read_text(encoding="utf-8")
    assert "http://127.0.0.1:54321/v1" in content
    assert "http://127.0.0.1:43210/v1" not in content
    assert "model/second" in content
    assert "model/first" not in content
    assert "32768" in content
    if harness_id == "omp":
        assert "4096" in content
    else:
        assert "4096" not in content
    assert not list(config_path.parent.glob(".frankenstein-config-*.tmp"))


@pytest.mark.parametrize(
    "command",
    [
        [],
        "python -c pass",
        ["python", ""],
        ["python", "bad\x00argument"],
    ],
)
def test_wrapper_rejects_invalid_commands(command):
    with pytest.raises(wrapper.WindowsInferenceHarnessWrapperError):
        wrapper.run_wrapped_harness(
            command,
            environment={
                "FRANKENSTEIN_INFERENCE_PIPE": r"\\.\pipe\frankenstein-inference-abc",
                "FRANKENSTEIN_INFERENCE_HTTP_TOKEN": "x" * 48,
            },
        )



def test_wrapper_rejects_harness_state_outside_project_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(
        wrapper.WindowsInferenceHarnessWrapperError,
        match="inside AppContainer local storage",
    ):
        wrapper.run_wrapped_harness(
            [sys.executable, "-c", "pass"],
            environment={
                "LOCALAPPDATA": str(tmp_path / "appcontainer-local"),
                "FRANKENSTEIN_INFERENCE_PIPE": r"\\.\pipe\frankenstein-inference-abc",
                "FRANKENSTEIN_INFERENCE_HTTP_TOKEN": "x" * 48,
                "FRANKENSTEIN_HARNESS_ID": "hermes",
                "FRANKENSTEIN_TASK_ID": "task-isolation",
                "FRANKENSTEIN_HARNESS_STATE_ROOT": str(tmp_path.parent / "outside"),
            },
        )
