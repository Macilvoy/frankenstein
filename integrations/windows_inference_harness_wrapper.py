"""Run one harness beside its execution-scoped local inference HTTP bridge.

This wrapper must itself be launched inside the execution's AppContainer and
Job Object. The bridge binds loopback from that same AppContainer so sibling
harness processes can use the ordinary OpenAI-compatible HTTP client without
granting the full-trust supervisor loopback access to the sandbox.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
from collections.abc import Sequence

from integrations.windows_inference_http_bridge import WindowsInferenceHttpBridge
from integrations.windows_inference_ipc import WindowsInferencePipeClient

_PIPE_ENV = "FRANKENSTEIN_INFERENCE_PIPE"
_TOKEN_ENV = "FRANKENSTEIN_INFERENCE_HTTP_TOKEN"
_LOCAL_BASE_URL_ENV = "FRANKENSTEIN_LOCAL_MODEL_BASE_URL"
_LOCAL_API_KEY_ENV = "FRANKENSTEIN_LOCAL_MODEL_API_KEY"


class WindowsInferenceHarnessWrapperError(RuntimeError):
    """Safe failure to prepare the in-container inference bridge."""


def build_harness_environment(
    source: dict[str, str],
    *,
    base_url: str,
    token: str,
) -> dict[str, str]:
    if not isinstance(source, dict) or not all(
        isinstance(key, str) and isinstance(value, str)
        for key, value in source.items()
    ):
        raise WindowsInferenceHarnessWrapperError("Harness environment is invalid.")
    if not isinstance(base_url, str) or not base_url.startswith("http://127.0.0.1:"):
        raise WindowsInferenceHarnessWrapperError("Inference bridge URL is invalid.")
    if not isinstance(token, str) or not 32 <= len(token) <= 256:
        raise WindowsInferenceHarnessWrapperError("Inference bridge capability is invalid.")

    environment = dict(source)
    environment.pop(_PIPE_ENV, None)
    environment.pop(_TOKEN_ENV, None)
    environment[_LOCAL_BASE_URL_ENV] = base_url
    environment[_LOCAL_API_KEY_ENV] = token
    return environment


def run_wrapped_harness(
    command: Sequence[str],
    *,
    environment: dict[str, str] | None = None,
) -> int:
    if (
        isinstance(command, (str, bytes))
        or not isinstance(command, Sequence)
        or not command
        or any(not isinstance(item, str) or not item or "\x00" in item for item in command)
    ):
        raise WindowsInferenceHarnessWrapperError("Harness command is invalid.")

    source = dict(os.environ if environment is None else environment)
    pipe_name = source.pop(_PIPE_ENV, None)
    token = source.pop(_TOKEN_ENV, None)
    if not isinstance(pipe_name, str) or not pipe_name.startswith(
        r"\\.\pipe\frankenstein-inference-"
    ):
        raise WindowsInferenceHarnessWrapperError("Execution inference pipe is unavailable.")
    if not isinstance(token, str) or not 32 <= len(token) <= 256:
        raise WindowsInferenceHarnessWrapperError("Execution inference capability is unavailable.")

    client = WindowsInferencePipeClient(pipe_name)
    bridge = WindowsInferenceHttpBridge(client=client, token=token)
    child = None
    previous_handlers: dict[int, object] = {}
    try:
        bridge.start()
        child_environment = build_harness_environment(
            source,
            base_url=bridge.base_url,
            token=token,
        )

        def forward_signal(signum, _frame):
            process = child
            if process is not None and process.poll() is None:
                try:
                    process.send_signal(signum)
                except OSError:
                    pass

        for signum in (signal.SIGINT, signal.SIGTERM):
            try:
                previous_handlers[signum] = signal.getsignal(signum)
                signal.signal(signum, forward_signal)
            except (OSError, ValueError):
                pass

        child = subprocess.Popen(
            list(command),
            env=child_environment,
            stdin=None,
            stdout=None,
            stderr=None,
            shell=False,
            close_fds=True,
        )
        return child.wait()
    except WindowsInferenceHarnessWrapperError:
        raise
    except Exception:
        raise WindowsInferenceHarnessWrapperError(
            "Execution-scoped inference harness could not start."
        ) from None
    finally:
        if child is not None and child.poll() is None:
            try:
                child.terminate()
                child.wait(timeout=5)
            except Exception:
                try:
                    child.kill()
                except Exception:
                    pass
        for signum, handler in previous_handlers.items():
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass
        bridge.close()
        source.clear()


def main(argv: Sequence[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments or arguments[0] != "--" or len(arguments) < 2:
        return 2
    try:
        return run_wrapped_harness(arguments[1:])
    except WindowsInferenceHarnessWrapperError:
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
