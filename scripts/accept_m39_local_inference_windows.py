"""Target-Windows acceptance for real Hermes/OMP local-model inference.

The script uses the already stored OS credential. It never prints credentials,
prompts, completions, or raw harness output.
"""
from __future__ import annotations

import argparse
import os
import secrets
import shutil
import sys
import threading
import uuid
from pathlib import Path
from typing import Sequence

from integrations.local_model_inference_gateway import (
    create_local_model_inference_handler_factory,
)
from integrations.windows_appcontainer_child import (
    WindowsAppContainerChildError,
    WindowsAppContainerChildProcess,
)
from integrations.windows_appcontainer_runtime_access import (
    WindowsAppContainerRuntimeAccessError,
)
from integrations.windows_supervisor_deployment import current_process_user_sid
from integrations.windows_inference_ipc import WindowsInferencePipeServer

_ACCEPTANCE_PROMPT = "Reply with exactly the single word PONG. Do not use tools."


class LocalInferenceAcceptanceError(RuntimeError):
    """Safe local inference acceptance failure."""


def _python_runtime() -> tuple[Path, str]:
    executable = Path(getattr(sys, "_base_executable", sys.executable)).resolve()
    if not executable.is_file():
        executable = Path(sys.executable).resolve()
    if not executable.is_file():
        raise LocalInferenceAcceptanceError("A usable base Python interpreter is required.")
    repository_root = Path(__file__).resolve().parents[1]
    venv_root = Path(sys.executable).resolve().parent.parent
    site_packages = venv_root / "Lib" / "site-packages"
    paths = [str(repository_root)]
    if site_packages.is_dir():
        paths.append(str(site_packages))
    for item in sys.path:
        if isinstance(item, str) and item and item not in paths:
            paths.append(item)
    return executable, os.pathsep.join(paths)


def _base_environment(pythonpath: str) -> dict[str, str]:
    names = (
        "PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LOCALAPPDATA",
        "APPDATA", "PROGRAMDATA", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
        "PATHEXT", "COMSPEC",
    )
    environment = {
        name: value for name in names
        if isinstance((value := os.environ.get(name)), str)
    }
    environment["PYTHONPATH"] = pythonpath
    return environment


def _resolve_executable(name: str, explicit: str | None) -> str:
    candidate = explicit or shutil.which(name)
    if not isinstance(candidate, str) or not candidate:
        raise LocalInferenceAcceptanceError(f"{name} executable was not found.")
    path = Path(candidate).resolve()
    if not path.is_file() or path.suffix.casefold() in {".cmd", ".bat"}:
        raise LocalInferenceAcceptanceError(
            f"{name} must resolve to a directly executable Windows binary."
        )
    return str(path)


def _harness_command(harness_id: str, executable: str, model_id: str) -> tuple[str, ...]:
    if harness_id == "hermes":
        return (
            executable,
            "chat",
            "--oneshot",
            "--model",
            model_id,
            "-q",
            _ACCEPTANCE_PROMPT,
        )
    if harness_id == "omp":
        return (
            executable,
            "--model",
            model_id,
            "--max-time",
            "10m",
            "-p",
            _ACCEPTANCE_PROMPT,
        )
    raise LocalInferenceAcceptanceError("Unsupported inference acceptance harness.")


def _run_one(
    *,
    harness_id: str,
    executable: str,
    python_executable: Path,
    pythonpath: str,
    handler_factory,
    working_directory: Path,
) -> None:
    execution_id = uuid.uuid4().hex
    task_id = f"local-inference-acceptance-{harness_id}"
    attempt_id = uuid.uuid4().hex
    handler = handler_factory(task_id, attempt_id, harness_id, execution_id)
    selected_model = getattr(handler, "model", None)
    model_id = getattr(selected_model, "identifier", None)
    if not isinstance(model_id, str) or not model_id.strip():
        handler.close()
        raise LocalInferenceAcceptanceError("The active local model was not detected.")
    command = _harness_command(harness_id, executable, model_id)
    token = secrets.token_urlsafe(36)
    pipe_name = rf"\\.\pipe\frankenstein-inference-{execution_id}"
    environment = _base_environment(pythonpath)
    environment.update({
        "FRANKENSTEIN_INFERENCE_PIPE": pipe_name,
        "FRANKENSTEIN_INFERENCE_HTTP_TOKEN": token,
        "FRANKENSTEIN_HARNESS_ID": harness_id,
        "FRANKENSTEIN_TASK_ID": task_id,
        "FRANKENSTEIN_LOCAL_MODEL_ID": model_id,
    })
    if isinstance(getattr(selected_model, "context_window", None), int):
        environment["FRANKENSTEIN_LOCAL_MODEL_CONTEXT_WINDOW"] = str(selected_model.context_window)
    if isinstance(getattr(selected_model, "max_output_tokens", None), int):
        environment["FRANKENSTEIN_LOCAL_MODEL_MAX_OUTPUT_TOKENS"] = str(selected_model.max_output_tokens)
    wrapper_command = (
        str(python_executable),
        "-m",
        "integrations.windows_inference_harness_wrapper",
        "--",
        *command,
    )

    child = None
    server = None
    server_thread = None
    errors: list[BaseException] = []
    listening = threading.Event()
    try:
        from integrations.windows_appcontainer_runtime_access import (
            WindowsAppContainerRuntimeAccess,
        )

        child = WindowsAppContainerChildProcess.create_suspended(
            wrapper_command,
            cwd=working_directory,
            environment=environment,
            execution_id=execution_id,
            task_id=task_id,
            runtime_access_factory=lambda package_sid: WindowsAppContainerRuntimeAccess(
                package_sid,
                harness_id=harness_id,
                harness_executable=executable,
                python_executable=python_executable,
            ),
        )

        def on_frame(frame) -> None:
            try:
                handler.handle_frame(frame, server.send_frame)
            except BaseException as exc:
                errors.append(exc)
                server.cancel()

        server = WindowsInferencePipeServer(
            endpoint_id=execution_id,
            user_sid=current_process_user_sid(),
            package_sid=child.package_sid,
            job_handle=child.job_handle,
            on_frame=on_frame,
        )

        def serve() -> None:
            try:
                server.serve(on_listening=listening.set)
            except BaseException as exc:
                errors.append(exc)

        server_thread = threading.Thread(
            target=serve,
            name=f"frankenstein-{harness_id}-inference-acceptance",
            daemon=True,
        )
        server_thread.start()
        if not listening.wait(10):
            raise LocalInferenceAcceptanceError("Inference pipe did not become ready.")

        child.resume()
        exit_code = child.wait(660)
        stdout = child.stdout.read().decode("utf-8", errors="replace")
        stderr = child.stderr.read().decode("utf-8", errors="replace")
        if exit_code != 0:
            raise LocalInferenceAcceptanceError(
                f"{harness_id} exited unsuccessfully (process exit code {exit_code})."
            )
        if server.authenticated_client_pid != child.pid:
            raise LocalInferenceAcceptanceError("Inference pipe authenticated an unexpected process.")
        if "PONG" not in stdout.upper():
            raise LocalInferenceAcceptanceError(
                f"{harness_id} completed without the expected response marker."
            )
        if token in stdout or token in stderr:
            raise LocalInferenceAcceptanceError("Execution capability appeared in harness output.")
        if errors:
            raise LocalInferenceAcceptanceError("Inference pipe or gateway failed.")
    except LocalInferenceAcceptanceError:
        raise
    except WindowsAppContainerChildError as exc:
        raise LocalInferenceAcceptanceError(
            f"{harness_id} AppContainer child setup failed: {exc}"
        ) from None
    except WindowsAppContainerRuntimeAccessError as exc:
        # This exception class deliberately emits only safe stage/reason text,
        # never raw paths, ACL output, credentials, or process arguments.
        raise LocalInferenceAcceptanceError(
            f"{harness_id} runtime access setup failed: {exc}"
        ) from None
    except Exception as exc:
        # Report only the exception type. Native exception text can contain
        # paths, request metadata, or other environment-specific details.
        raise LocalInferenceAcceptanceError(
            f"{harness_id} acceptance failed ({type(exc).__name__})."
        ) from None
    finally:
        if server is not None:
            try:
                server.cancel()
            except Exception:
                pass
        if server_thread is not None:
            server_thread.join(timeout=15)
            if server_thread.is_alive():
                try:
                    server.cancel()
                except Exception:
                    pass
                server_thread.join(timeout=5)
        try:
            if child is not None:
                child.close()
        finally:
            try:
                handler.close()
            except Exception:
                pass
            finally:
                environment.clear()
                token = ""


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify real local-model inference through the AppContainer gateway."
    )
    parser.add_argument("--harness", choices=("hermes", "omp", "all"), default="all")
    parser.add_argument("--hermes-executable")
    parser.add_argument("--omp-executable")
    args = parser.parse_args(argv)

    if os.name != "nt":
        parser.error("This acceptance test runs only on Windows.")

    try:
        python_executable, pythonpath = _python_runtime()
        working_directory = Path.cwd()
        handler_factory = create_local_model_inference_handler_factory()
        selected = ("hermes", "omp") if args.harness == "all" else (args.harness,)
        failures: list[str] = []
        for harness_id in selected:
            try:
                executable = _resolve_executable(
                    harness_id,
                    args.hermes_executable if harness_id == "hermes" else args.omp_executable,
                )
                _run_one(
                    harness_id=harness_id,
                    executable=executable,
                    python_executable=python_executable,
                    pythonpath=pythonpath,
                    handler_factory=handler_factory,
                    working_directory=working_directory,
                )
                print(f"[PASS] {harness_id}: real local inference completed; output withheld.")
            except LocalInferenceAcceptanceError as exc:
                failures.append(f"{harness_id}: {exc}")
                sys.stderr.write(f"[FAIL] {failures[-1]}\n")
        if failures:
            return 1
        return 0
    except LocalInferenceAcceptanceError as exc:
        sys.stderr.write(f"[FAIL] {exc} Output and credential details were withheld.\n")
        return 1
    except Exception:
        sys.stderr.write("[FAIL] Local inference acceptance could not start.\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
