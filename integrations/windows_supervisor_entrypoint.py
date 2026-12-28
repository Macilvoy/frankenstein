"""Supervisor-side inherited-handle bootstrap entrypoint.

The application composition root supplies a lifecycle factory. This module
validates the actual OS parent relationship before accepting the ephemeral
request, removes inherited-handle status, and publishes readiness only when
the lifecycle reports that durable setup and IPC/capture startup are complete.
"""
from __future__ import annotations

import ctypes
import os
import re
from collections.abc import Callable, MutableMapping
from typing import Any

from integrations.windows_supervisor_bootstrap import SupervisorBootstrapReady
from integrations.windows_supervisor_bootstrap_transport import (
    WindowsSupervisorBootstrapChannel,
)


_READ_HANDLE_ENV = "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE"
_WRITE_HANDLE_ENV = "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE"
_HANDLE_RE = re.compile(r"^[1-9][0-9]{0,19}$")


class WindowsSupervisorEntrypointError(RuntimeError):
    """Detached supervisor bootstrap could not be authenticated or initialized."""


def _parse_inherited_handle(value: Any, name: str) -> int:
    if not isinstance(value, str) or not _HANDLE_RE.fullmatch(value):
        raise WindowsSupervisorEntrypointError(f"{name} is missing or invalid.")
    handle = int(value)
    if handle > 0xFFFFFFFFFFFFFFFF:
        raise WindowsSupervisorEntrypointError(f"{name} is outside the native handle range.")
    return handle


def run_supervisor_bootstrap(
    *,
    lifecycle_factory: Callable[[Any], Any],
    environ: MutableMapping[str, str] | None = None,
    process_api: Any | None = None,
    pipe_api: Any | None = None,
) -> Any:
    """Consume one inherited request and run its durable lifecycle.

    The supplied factory must build WindowsSupervisorExecutionLifecycle from
    the process's trusted root, database configuration, and redaction provider.
    The launcher verifies the created process's OS-reported parent PID against
    the request before sending it. The child then accepts the one-shot request
    only through its explicitly inherited pipe handles; those parent-side write
    handles are not inherited by any other process. The readiness callback is
    invoked only after capability, manifest, starting journal, output capture,
    and authenticated IPC are ready.
    """
    if not callable(lifecycle_factory):
        raise TypeError("lifecycle_factory must be callable")
    environment = os.environ if environ is None else environ
    read_value = environment.pop(_READ_HANDLE_ENV, None)
    write_value = environment.pop(_WRITE_HANDLE_ENV, None)
    parsed_handles: list[int] = []
    parse_errors: list[BaseException] = []
    for value, name in (
        (read_value, _READ_HANDLE_ENV),
        (write_value, _WRITE_HANDLE_ENV),
    ):
        try:
            parsed_handles.append(_parse_inherited_handle(value, name))
        except BaseException as exc:
            parse_errors.append(exc)
    if parse_errors:
        if parsed_handles:
            closer = pipe_api or _InheritedPipeHandleApi()
            for handle in parsed_handles:
                try:
                    closer.close(handle)
                except Exception:
                    pass
        raise parse_errors[0]
    read_handle, write_handle = parsed_handles
    if read_handle == write_handle:
        closer = pipe_api or _InheritedPipeHandleApi()
        closer.close(read_handle)
        raise WindowsSupervisorEntrypointError("Bootstrap pipe handles must be distinct.")

    native_process = process_api or _WindowsSupervisorEntrypointProcessApi()
    pipe_backend = pipe_api or _InheritedPipeHandleApi()
    channel = None
    try:
        # Clear inheritance before any child process can be created by Python
        # runtime setup or by the execution lifecycle.
        native_process.clear_inherit(read_handle)
        native_process.clear_inherit(write_handle)
        channel = WindowsSupervisorBootstrapChannel(
            read_handle=read_handle,
            write_handle=write_handle,
            role="supervisor",
            api=pipe_backend,
        )
        request = channel.receive_request()

        try:
            lifecycle = lifecycle_factory(request)
            if not callable(getattr(lifecycle, "run", None)):
                raise WindowsSupervisorEntrypointError("Lifecycle factory returned an invalid host.")
            execution_id = getattr(lifecycle, "execution_id", None)
            if not isinstance(execution_id, str):
                raise WindowsSupervisorEntrypointError("Lifecycle host has no execution identity.")
        except Exception as exc:
            detail = str(exc).replace("\\r", " ").replace("\\n", " ").strip()
            try:
                channel.send_startup_error(
                    type(exc).__name__, detail or "No error detail available.",
                )
            except Exception:
                pass
            raise

        published = False

        def publish_ready() -> None:
            nonlocal published
            if published:
                raise WindowsSupervisorEntrypointError("Readiness can be published only once.")
            manifest = getattr(lifecycle, "manifest", None)
            endpoint_id = getattr(manifest, "endpoint_id", None)
            ready = SupervisorBootstrapReady(
                nonce=request.nonce,
                supervisor_pid=os.getpid(),
                execution_id=execution_id,
                endpoint_id=endpoint_id,
                capability=getattr(lifecycle, "bootstrap_capability", None),
            )
            channel.send_ready(ready)
            published = True

        try:
            result = lifecycle.run(on_ready=publish_ready)
            if not published:
                raise WindowsSupervisorEntrypointError(
                    "Lifecycle returned without publishing readiness after durable setup."
                )
            return result
        except Exception as exc:
            # Keep the inherited response writer open until the parent has
            # received a bounded explanation for any post-request startup error.
            if not published:
                try:
                    detail = str(exc).replace("\\r", " ").replace("\\n", " ").strip()
                    channel.send_startup_error(
                        type(exc).__name__, detail or "No error detail available.",
                    )
                except Exception:
                    pass
            raise
    finally:
        if channel is not None:
            channel.close()
        else:
            # If channel construction failed after inheritance was cleared,
            # close both raw handles rather than leaking them in the process.
            for handle in (read_handle, write_handle):
                try:
                    pipe_backend.close(handle)
                except Exception:
                    pass


class _WindowsSupervisorEntrypointProcessApi:
    HANDLE_FLAG_INHERIT = 0x00000001

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Detached supervisor entrypoint is Windows-only.")
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.SetHandleInformation.argtypes = [
            ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
        ]
        self._kernel.SetHandleInformation.restype = ctypes.c_int

    def clear_inherit(self, handle: int) -> None:
        if not self._kernel.SetHandleInformation(handle, self.HANDLE_FLAG_INHERIT, 0):
            code = ctypes.get_last_error()
            raise WindowsSupervisorEntrypointError(
                f"Could not clear inherited-handle flag (Windows error {code})."
            )


class _InheritedPipeHandleApi:
    """Read/write/close adapter for already-inherited anonymous pipe handles."""

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Inherited bootstrap pipes are Windows-only.")
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._kernel.ReadFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        self._kernel.ReadFile.restype = ctypes.c_int
        self._kernel.WriteFile.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_ulong), ctypes.c_void_p,
        ]
        self._kernel.WriteFile.restype = ctypes.c_int
        self._kernel.CloseHandle.argtypes = [ctypes.c_void_p]
        self._kernel.CloseHandle.restype = ctypes.c_int

    def read(self, handle: int, size: int) -> bytes:
        buffer = ctypes.create_string_buffer(size)
        count = ctypes.c_ulong()
        if not self._kernel.ReadFile(handle, buffer, size, ctypes.byref(count), None):
            code = ctypes.get_last_error()
            if code in (109, 232):
                return b""
            raise OSError(code, "ReadFile(inherited bootstrap pipe) failed", None, code)
        return buffer.raw[:count.value]

    def write(self, handle: int, payload: bytes) -> int:
        buffer = ctypes.create_string_buffer(payload, len(payload))
        count = ctypes.c_ulong()
        if not self._kernel.WriteFile(handle, buffer, len(payload), ctypes.byref(count), None):
            code = ctypes.get_last_error()
            raise OSError(code, "WriteFile(inherited bootstrap pipe) failed", None, code)
        return int(count.value)

    def close(self, handle: int) -> None:
        if not self._kernel.CloseHandle(handle):
            code = ctypes.get_last_error()
            raise OSError(code, "CloseHandle(inherited bootstrap pipe) failed", None, code)

def _send_prebootstrap_error(
    exc: Exception, *, environment: MutableMapping[str, str] | None = None,
) -> None:
    """Best-effort bounded diagnostic over the already inherited ready pipe."""
    environment = os.environ if environment is None else environment
    read_value = environment.get(_READ_HANDLE_ENV)
    write_value = environment.get(_WRITE_HANDLE_ENV)
    try:
        read_handle = _parse_inherited_handle(read_value, _READ_HANDLE_ENV)
        write_handle = _parse_inherited_handle(write_value, _WRITE_HANDLE_ENV)
        if read_handle == write_handle:
            return
        api = _InheritedPipeHandleApi()
        channel = WindowsSupervisorBootstrapChannel(
            read_handle=read_handle,
            write_handle=write_handle,
            role="supervisor",
            api=api,
        )
        try:
            detail = str(exc).replace("\r", " ").replace("\n", " ").strip()[:240]
            channel.send_startup_error(type(exc).__name__, detail or "No error detail available.")
        finally:
            channel.close()
    except Exception:
        # Diagnostics must never mask the original startup failure.
        return


def main(argv=None) -> int:
    """Run the installed, trust-anchored detached supervisor entrypoint."""
    # run_supervisor_bootstrap removes these values from its environment before
    # touching the inherited handles. Keep a private copy so failures during
    # handle validation/request reception can still report over the ready pipe.
    bootstrap_environment = {
        _READ_HANDLE_ENV: os.environ.get(_READ_HANDLE_ENV, ""),
        _WRITE_HANDLE_ENV: os.environ.get(_WRITE_HANDLE_ENV, ""),
    }
    try:
        import argparse
        from integrations.windows_acl_handles import WindowsDirectoryIdentity
        from integrations.windows_supervisor_deployment import (
            load_trusted_deployment_config,
            run_installed_supervisor_bootstrap,
        )

        parser = argparse.ArgumentParser(prog="frankenstein-windows-supervisor")
        parser.add_argument("--deployment-config", required=True)
        parser.add_argument("--database-config-root", required=True)
        parser.add_argument("--database-schema")
        parser.add_argument("--trusted-directory-volume-serial", required=True, type=int)
        parser.add_argument("--trusted-directory-file-index", required=True, type=int)
        parser.add_argument("--trusted-directory-dacl-sddl", required=True)
        parser.add_argument("--trusted-file-dacl-sddl", required=True)
        parser.add_argument("--enable-local-model-inference", action="store_true")
        args = parser.parse_args(argv)

        deployment = load_trusted_deployment_config(
            args.deployment_config,
            trusted_directory_identity=WindowsDirectoryIdentity(
                args.trusted_directory_volume_serial,
                args.trusted_directory_file_index,
            ),
            trusted_directory_dacl_sddl=args.trusted_directory_dacl_sddl,
            trusted_file_dacl_sddl=args.trusted_file_dacl_sddl,
        )
        run_installed_supervisor_bootstrap(
            deployment=deployment,
            database_config_root=args.database_config_root,
            database_schema=args.database_schema,
            enable_local_model_inference=args.enable_local_model_inference,
        )
        return 0
    except Exception as exc:
        _send_prebootstrap_error(exc, environment=bootstrap_environment)
        raise


if __name__ == "__main__":
    raise SystemExit(main())

