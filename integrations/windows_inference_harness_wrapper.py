"""Run one harness beside its execution-scoped local inference HTTP bridge.

This wrapper must itself be launched inside the execution's AppContainer and
Job Object. The bridge binds loopback from that same AppContainer so sibling
harness processes can use the ordinary OpenAI-compatible HTTP client without
granting the full-trust supervisor loopback access to the sandbox.
"""
from __future__ import annotations

import json
import os
import signal
import hashlib
import secrets
import subprocess
import sys
from collections.abc import Sequence

from integrations.windows_inference_http_bridge import WindowsInferenceHttpBridge
from integrations.windows_inference_ipc import WindowsInferencePipeClient

_PIPE_ENV = "FRANKENSTEIN_INFERENCE_PIPE"
_TOKEN_ENV = "FRANKENSTEIN_INFERENCE_HTTP_TOKEN"
_LOCAL_BASE_URL_ENV = "FRANKENSTEIN_LOCAL_MODEL_BASE_URL"
_LOCAL_API_KEY_ENV = "FRANKENSTEIN_LOCAL_MODEL_API_KEY"
_LOCAL_MODEL_ID_ENV = "FRANKENSTEIN_LOCAL_MODEL_ID"
_LOCAL_CONTEXT_WINDOW_ENV = "FRANKENSTEIN_LOCAL_MODEL_CONTEXT_WINDOW"
_LOCAL_MAX_TOKENS_ENV = "FRANKENSTEIN_LOCAL_MODEL_MAX_OUTPUT_TOKENS"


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


def _is_reparse_path(path: str) -> bool:
    if os.path.islink(path):
        return True
    isjunction = getattr(os.path, "isjunction", None)
    return bool(isjunction(path)) if callable(isjunction) else False


def _ensure_private_directory(root: str, target: str) -> str:
    trusted_root = os.path.realpath(root)
    absolute_target = os.path.abspath(target)
    try:
        common = os.path.commonpath((trusted_root, absolute_target))
    except ValueError:
        raise WindowsInferenceHarnessWrapperError("Private config path is outside task storage.") from None
    if os.path.normcase(common) != os.path.normcase(trusted_root):
        raise WindowsInferenceHarnessWrapperError("Private config path is outside task storage.")
    relative = os.path.relpath(absolute_target, trusted_root)
    current = trusted_root
    if relative != ".":
        for component in relative.split(os.sep):
            if component in {"", ".", ".."}:
                raise WindowsInferenceHarnessWrapperError("Private config path contains an unsafe component.")
            current = os.path.join(current, component)
            try:
                os.mkdir(current)
            except FileExistsError:
                pass
            except OSError:
                raise WindowsInferenceHarnessWrapperError("Private config directory could not be created.") from None
            if _is_reparse_path(current) or not os.path.isdir(current):
                raise WindowsInferenceHarnessWrapperError("Private config directory is not a safe directory.")
    return current


def build_private_harness_config(
    root: str | os.PathLike[str],
    *,
    trusted_root: str | os.PathLike[str],
    harness_id: str,
    base_url: str,
    model_id: str,
    context_window: int | None = None,
    max_output_tokens: int | None = None,
) -> dict[str, str]:
    """Atomically refresh a private, credential-free provider config for one harness run."""
    directory = os.fspath(root)
    trusted_directory = os.fspath(trusted_root)
    if not isinstance(directory, str) or not os.path.isabs(directory):
        raise WindowsInferenceHarnessWrapperError("Private inference config root must be absolute.")
    if not isinstance(trusted_directory, str) or not os.path.isabs(trusted_directory):
        raise WindowsInferenceHarnessWrapperError("Trusted task storage root must be absolute.")
    if not isinstance(base_url, str) or not base_url.startswith("http://127.0.0.1:"):
        raise WindowsInferenceHarnessWrapperError("Inference bridge URL is invalid.")

    if not isinstance(model_id, str) or not model_id.strip() or len(model_id) > 512:
        raise WindowsInferenceHarnessWrapperError("Detected local model identity is invalid.")
    if any(ord(character) < 32 or ord(character) == 127 for character in model_id):
        raise WindowsInferenceHarnessWrapperError("Detected local model identity is invalid.")
    for value, label in ((context_window, "context window"), (max_output_tokens, "maximum output tokens")):
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 1
        ):
            raise WindowsInferenceHarnessWrapperError(f"Detected local model {label} is invalid.")

    root_path = _ensure_private_directory(trusted_directory, directory)
    quoted_url = json.dumps(base_url)
    quoted_model = json.dumps(model_id)

    if harness_id == "hermes":
        config = (
            "model:\n"
            f"  default: {quoted_model}\n"
            '  provider: "custom"\n'
            f"  base_url: {quoted_url}\n"
            f'  api_key: "${{{_LOCAL_API_KEY_ENV}}}"\n'
            + (f"  context_length: {context_window}\n" if context_window is not None else "")
        )
        path = os.path.join(root_path, "config.yaml")
        environment = {"HERMES_HOME": root_path}
    elif harness_id == "omp":
        agent_directory = _ensure_private_directory(root_path, os.path.join(root_path, "omp-agent"))
        config = (
            "providers:\n"
            "  unsloth:\n"
            f"    baseUrl: {quoted_url}\n"
            '    api: "openai-completions"\n'
            f"    apiKey: {_LOCAL_API_KEY_ENV}\n"
            "    authHeader: true\n"
            "    models:\n"
            f"      - id: {quoted_model}\n"
            '        name: "Frankenstein Local Model"\n'
            + (f"        contextWindow: {context_window}\n" if context_window is not None else "")
            + (f"        maxTokens: {max_output_tokens}\n" if max_output_tokens is not None else "")
            f"        contextWindow: {_LOCAL_CONTEXT_WINDOW}\n"
            f"        maxTokens: {_LOCAL_MAX_TOKENS}\n"
        )
        path = os.path.join(agent_directory, "models.yml")
        environment = {"PI_CODING_AGENT_DIR": agent_directory}
    else:
        raise WindowsInferenceHarnessWrapperError("Harness has no private inference config adapter.")

    temporary_path = os.path.join(
        os.path.dirname(path), ".frankenstein-config-" + secrets.token_hex(16) + ".tmp",
    )
    if _is_reparse_path(path) or (os.path.lexists(path) and not os.path.isfile(path)):
        raise WindowsInferenceHarnessWrapperError("Private inference config file is not a safe regular file.")
    try:
        with open(temporary_path, "x", encoding="utf-8", newline="\n") as stream:
            stream.write(config)
        os.replace(temporary_path, path)
    except OSError:
        try:
            os.unlink(temporary_path)
        except OSError:
            pass
        raise WindowsInferenceHarnessWrapperError(
            "Private inference configuration could not be refreshed safely."
        ) from None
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
    harness_id = source.pop("FRANKENSTEIN_HARNESS_ID", None)
    task_id = source.pop("FRANKENSTEIN_TASK_ID", None)
    state_root = source.pop("FRANKENSTEIN_HARNESS_STATE_ROOT", None)
    if not isinstance(pipe_name, str) or not pipe_name.startswith(
        r"\\.\pipe\frankenstein-inference-"
    ):
        raise WindowsInferenceHarnessWrapperError("Execution inference pipe is unavailable.")
    if not isinstance(token, str) or not 32 <= len(token) <= 256:
        raise WindowsInferenceHarnessWrapperError("Execution inference capability is unavailable.")
    if harness_id not in {"hermes", "omp"}:
        raise WindowsInferenceHarnessWrapperError("Harness identity is not permitted.")
    if not isinstance(task_id, str) or not task_id or len(task_id) > 256:
        raise WindowsInferenceHarnessWrapperError("Harness task identity is invalid.")
    if not isinstance(state_root, str) or not os.path.isabs(state_root):
        raise WindowsInferenceHarnessWrapperError("Persistent harness state root is invalid.")
    local_app_data = source.get("LOCALAPPDATA")
    if not isinstance(local_app_data, str) or not os.path.isabs(local_app_data):
        raise WindowsInferenceHarnessWrapperError("AppContainer local storage root is invalid.")
    resolved_local_app_data = os.path.realpath(local_app_data)
    resolved_state_root = os.path.realpath(state_root)
    try:
        common_root = os.path.commonpath((resolved_local_app_data, resolved_state_root))
        if os.path.normcase(common_root) != os.path.normcase(resolved_local_app_data):
            raise WindowsInferenceHarnessWrapperError(
                "Persistent harness state must remain inside AppContainer local storage."
            )
    except ValueError:
        raise WindowsInferenceHarnessWrapperError("Persistent harness state path is invalid.") from None
    task_component = hashlib.sha256(task_id.encode("utf-8")).hexdigest()[:32]
    profile_root = os.path.join(resolved_state_root, harness_id, task_component)

    try:
        client = WindowsInferencePipeClient(pipe_name)
        bridge = WindowsInferenceHttpBridge(client=client, token=token)
    except Exception:
        raise WindowsInferenceHarnessWrapperError(
            "Execution-scoped inference pipe client could not be initialized."
        ) from None
    child = None
    previous_handlers: dict[int, object] = {}
    try:
        bridge.start()
        model_id = source.get(_LOCAL_MODEL_ID_ENV)
        context_value = source.get(_LOCAL_CONTEXT_WINDOW_ENV)
        output_value = source.get(_LOCAL_MAX_TOKENS_ENV)
        try:
            context_window = int(context_value) if context_value is not None else None
            max_output_tokens = int(output_value) if output_value is not None else None
        except (TypeError, ValueError):
            raise WindowsInferenceHarnessWrapperError("Detected local model limits are invalid.") from None
        config_environment = build_private_harness_config(
            profile_root,
            trusted_root=resolved_state_root,
            harness_id=harness_id,
            base_url=bridge.base_url,
            model_id=model_id,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
        )
        child_environment = build_harness_environment(
            source,
            base_url=bridge.base_url,
            token=token,
        )
        child_environment.update(config_environment)
        child_environment.pop(_LOCAL_MODEL_ID_ENV, None)
        child_environment.pop(_LOCAL_CONTEXT_WINDOW_ENV, None)
        child_environment.pop(_LOCAL_MAX_TOKENS_ENV, None)
        if harness_id == "omp":
            child_environment.pop("PI_CONFIG_DIR", None)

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
    except WindowsInferenceHarnessWrapperError as exc:
        sys.stderr.write(f"{exc}\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
