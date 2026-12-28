from __future__ import annotations

import json
import os
import sys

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


def test_wrapper_hosts_bridge_and_launches_harness_with_only_scoped_local_capability(
    tmp_path,
    monkeypatch,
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
    source.update({
        "FRANKENSTEIN_INFERENCE_PIPE": r"\\.\pipe\frankenstein-inference-abc",
        "FRANKENSTEIN_INFERENCE_HTTP_TOKEN": "z" * 48,
    })
    child_code = (
        "import json,os,pathlib; "
        "pathlib.Path(os.environ['CAPTURE_PATH']).write_text(json.dumps(dict(os.environ)))"
    )
    source["CAPTURE_PATH"] = str(output_path)

    result = wrapper.run_wrapped_harness(
        [sys.executable, "-c", child_code],
        environment=source,
    )

    assert result == 0
    captured = json.loads(output_path.read_text(encoding="utf-8"))
    assert captured["FRANKENSTEIN_LOCAL_MODEL_BASE_URL"] == "http://127.0.0.1:43210/v1"
    assert captured["FRANKENSTEIN_LOCAL_MODEL_API_KEY"] == "z" * 48
    assert "FRANKENSTEIN_INFERENCE_PIPE" not in captured
    assert "FRANKENSTEIN_INFERENCE_HTTP_TOKEN" not in captured
    bridge = _FakeBridge.instances[-1]
    assert bridge.started is True
    assert bridge.closed is True
    assert bridge.client.pipe_name == source["FRANKENSTEIN_INFERENCE_PIPE"]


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
