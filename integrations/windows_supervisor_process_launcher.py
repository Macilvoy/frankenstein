"""Restricted-handle detached Windows supervisor process launcher."""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import threading
import time
from collections.abc import Mapping, Sequence
from typing import Any

from integrations.windows_supervisor_bootstrap import SupervisorBootstrapRequest
from integrations.windows_supervisor_bootstrap_transport import (
    WindowsSupervisorBootstrapChannel,
)


class WindowsSupervisorLaunchError(RuntimeError):
    """A detached supervisor could not be launched with the required boundary."""


_READ_HANDLE_ENV = "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_READ_HANDLE"
_WRITE_HANDLE_ENV = "FRANKENSTEIN_SUPERVISOR_BOOTSTRAP_WRITE_HANDLE"


class WindowsSupervisorProcessLauncher:
    """Launch a supervisor with exactly two inherited bootstrap pipe handles.

    The request itself is sent only after process creation over the pipe. No
    task arguments, environment values, or redaction material enter argv.
    """

    def __init__(self, *, backend: Any | None = None) -> None:
        self._backend = backend or _WindowsSupervisorProcessBackend()

    def launch(
        self,
        request: SupervisorBootstrapRequest,
        *,
        supervisor_command: Sequence[str],
        working_directory: str,
        environment: Mapping[str, str],
        channel_factory: Any | None = None,
    ) -> "WindowsSupervisorLaunch":
        if not isinstance(request, SupervisorBootstrapRequest):
            raise TypeError("request must be a SupervisorBootstrapRequest")
        if request.parent_pid != os.getpid():
            raise WindowsSupervisorLaunchError("Bootstrap request parent PID is not this process.")
        if (isinstance(supervisor_command, (str, bytes)) or not isinstance(supervisor_command, Sequence)
                or not supervisor_command or any(not isinstance(x, str) or not x or "\x00" in x
                                                  for x in supervisor_command)):
            raise ValueError("supervisor_command must be a non-empty NUL-free argument sequence")
        if not isinstance(working_directory, str) or not re.match(r"^(?:[A-Za-z]:\\|\\\\)", working_directory):
            raise ValueError("working_directory must be an absolute Windows path")
        if not re.match(r"^(?:[A-Za-z]:\\|\\\\)", supervisor_command[0]):
            raise ValueError("supervisor executable must be an absolute Windows path")
        if not isinstance(environment, Mapping):
            raise TypeError("environment must be a mapping")
        env: dict[str, str] = {}
        for key, value in environment.items():
            if (not isinstance(key, str) or not key or "=" in key or "\x00" in key
                    or not isinstance(value, str) or "\x00" in value):
                raise ValueError("supervisor environment contains an invalid entry")
            env[key] = value
        if _READ_HANDLE_ENV in env or _WRITE_HANDLE_ENV in env:
            raise ValueError("supervisor environment cannot override bootstrap handle variables")

        factory = channel_factory or WindowsSupervisorBootstrapChannel.create_pair
        parent_channel, supervisor_channel = factory()
        process_handle = None
        try:
            read_handle, write_handle = supervisor_channel.inherited_handles
            env[_READ_HANDLE_ENV] = str(read_handle)
            env[_WRITE_HANDLE_ENV] = str(write_handle)
            process_handle, pid = self._backend.create_process(
                list(supervisor_command), working_directory, env,
                (read_handle, write_handle),
            )
            if type(pid) is not int or pid <= 0 or process_handle is None:
                raise WindowsSupervisorLaunchError("Native launcher returned an invalid process identity.")
            # The OS process object, not the response payload, is authoritative
            # for the child PID and its actual inherited parent relationship.
            actual_parent_pid = self._backend.parent_pid(process_handle)
            if actual_parent_pid != request.parent_pid:
                raise WindowsSupervisorLaunchError("Launched supervisor parent-process identity did not match.")
            supervisor_channel.close()
            env.clear()
            return WindowsSupervisorLaunch(
                backend=self._backend, process_handle=process_handle,
                pid=pid, channel=parent_channel, request=request,
            )
        except BaseException:
            env.clear()
            try:
                supervisor_channel.close()
            except Exception:
                pass
            try:
                parent_channel.close()
            except Exception:
                pass
            if process_handle is not None:
                try:
                    self._backend.terminate(process_handle)
                except Exception:
                    pass
                try:
                    self._backend.close_process(process_handle)
                except Exception:
                    pass
            raise


class WindowsSupervisorLaunch:
    """Parent-side handle and one-shot handshake for a launched supervisor."""

    def __init__(self, *, backend: Any, process_handle: Any, pid: int,
                 channel: WindowsSupervisorBootstrapChannel,
                 request: SupervisorBootstrapRequest) -> None:
        self._backend = backend
        self._process_handle = process_handle
        self.pid = pid
        self.channel = channel
        self.request = request
        self._closed = False
        self._request_sent = False
        self._ready = False
        self._ready_result = None
        self._client_created = False

    def send_request(self) -> None:
        if self._closed or self._request_sent:
            raise WindowsSupervisorLaunchError("Supervisor launch request is closed or already sent.")
        try:
            self.channel.send_request(self.request)
        except OSError as exc:
            # A broken request pipe means the child closed its read end before
            # consuming the one-shot frame. Surface its native exit code when
            # available instead of hiding the startup failure behind WinError 109.
            wait_process = getattr(self._backend, "wait_process", None)
            get_exit_code = getattr(self._backend, "exit_code", None)
            exit_code = None
            process_exited = False
            try:
                # Broken-pipe delivery can race the child's final interpreter
                # shutdown. Give the native process object a short bounded
                # window to become signalled before falling back to the raw
                # pipe error; otherwise the most useful startup evidence is lost.
                if callable(wait_process):
                    process_exited = bool(wait_process(self._process_handle, 1500))
                if process_exited and callable(get_exit_code):
                    exit_code = get_exit_code(self._process_handle)
            except Exception:
                exit_code = None
            if process_exited:
                diagnostic = None
                try:
                    diagnostic = self.channel.receive_startup_error()
                except Exception:
                    diagnostic = None
                if diagnostic:
                    raise WindowsSupervisorLaunchError(
                        "Supervisor startup failed before consuming the bootstrap request "
                        f"(pid={self.pid}, exit_code={exit_code}): {diagnostic}"
                    ) from exc
            if exit_code is not None:
                raise WindowsSupervisorLaunchError(
                    "Supervisor exited before consuming the bootstrap request "
                    f"(pid={self.pid}, exit_code={exit_code})."
                ) from exc
            if process_exited:
                raise WindowsSupervisorLaunchError(
                    f"Supervisor exited before consuming the bootstrap request (pid={self.pid})."
                ) from exc
            raise WindowsSupervisorLaunchError(
                "Supervisor closed the bootstrap request pipe but remained alive "
                f"after the 1500ms diagnostic wait (pid={self.pid})."
            ) from exc
        self._request_sent = True

    def receive_ready(self, *, timeout_seconds: float = 30.0):
        if self._closed or not self._request_sent or self._ready:
            raise WindowsSupervisorLaunchError("Supervisor readiness is not currently expected.")
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or timeout_seconds <= 0
            or timeout_seconds > 300
        ):
            raise ValueError("timeout_seconds must be between 0 and 300")
        wait_process = getattr(self._backend, "wait_process", None)
        if not callable(wait_process):
            raise WindowsSupervisorLaunchError("Process backend cannot enforce a bounded readiness wait.")

        completed = threading.Event()
        outcome: dict[str, Any] = {}

        def read_ready() -> None:
            try:
                outcome["ready"] = self.channel.receive_ready(expected_nonce=self.request.nonce)
            except BaseException as exc:
                outcome["error"] = exc
            finally:
                completed.set()

        reader = threading.Thread(
            target=read_ready, name="frank-supervisor-bootstrap-ready", daemon=True,
        )
        reader.start()
        deadline = time.monotonic() + float(timeout_seconds)
        try:
            while not completed.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise WindowsSupervisorLaunchError("Supervisor readiness acknowledgement timed out.")
                if completed.wait(min(0.05, remaining)):
                    break
                if wait_process(self._process_handle, 0):
                    if not completed.wait(0.1):
                        raise WindowsSupervisorLaunchError(
                            "Supervisor process exited before readiness acknowledgement."
                        )
            if "error" in outcome:
                raise outcome["error"]
            ready = outcome.get("ready")
            if ready is None:
                raise WindowsSupervisorLaunchError(
                    f"Ready acknowledgement is missing (launched_pid={self.pid})."
                )
            if ready.supervisor_pid != self.pid:
                raise WindowsSupervisorLaunchError(
                    "Ready acknowledgement PID does not match the launched process "
                    f"(launched_pid={self.pid}, ready_pid={ready.supervisor_pid})."
                )
        except BaseException:
            try:
                self.terminate()
            except Exception:
                pass
            # Terminating the process closes its inherited pipe writer and
            # releases the reader from its bounded ReadFile operation.
            completed.wait(5.0)
            raise
        self._ready = True
        self._ready_result = ready
        return ready

    def create_client(self, *, api_factory: Any | None = None):
        """Create the authenticated IPC client from the nonce-verified ready secret."""
        if self._closed or not self._ready or self._ready_result is None or self._client_created:
            raise WindowsSupervisorLaunchError("A verified, unused readiness capability is required before creating a client.")
        from integrations.windows_supervisor_client import WindowsSupervisorExecutionClient

        ready = self._ready_result
        client = WindowsSupervisorExecutionClient(
            endpoint_id=ready.endpoint_id,
            execution_id=ready.execution_id,
            capability=ready.capability,
            api_factory=api_factory,
        )
        self._client_created = True
        self._ready_result = None
        return client

    def terminate(self) -> None:
        if self._closed:
            return
        self._backend.terminate(self._process_handle)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if not self._ready:
                try:
                    self._backend.terminate(self._process_handle)
                except Exception:
                    pass
            self.channel.close()
        finally:
            self._backend.close_process(self._process_handle)

    def __enter__(self) -> "WindowsSupervisorLaunch":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


class _STARTUPINFOEX(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_ulong), ("lpReserved", ctypes.c_wchar_p),
        ("lpDesktop", ctypes.c_wchar_p), ("lpTitle", ctypes.c_wchar_p),
        ("dwX", ctypes.c_ulong), ("dwY", ctypes.c_ulong),
        ("dwXSize", ctypes.c_ulong), ("dwYSize", ctypes.c_ulong),
        ("dwXCountChars", ctypes.c_ulong), ("dwYCountChars", ctypes.c_ulong),
        ("dwFillAttribute", ctypes.c_ulong), ("dwFlags", ctypes.c_ulong),
        ("wShowWindow", ctypes.c_ushort), ("cbReserved2", ctypes.c_ushort),
        ("lpReserved2", ctypes.c_void_p), ("hStdInput", ctypes.c_void_p),
        ("hStdOutput", ctypes.c_void_p), ("hStdError", ctypes.c_void_p),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", ctypes.c_void_p), ("hThread", ctypes.c_void_p),
        ("dwProcessId", ctypes.c_ulong), ("dwThreadId", ctypes.c_ulong),
    ]


class _PROCESS_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("Reserved1", ctypes.c_void_p), ("PebBaseAddress", ctypes.c_void_p),
        ("Reserved2", ctypes.c_void_p * 2), ("UniqueProcessId", ctypes.c_size_t),
        ("InheritedFromUniqueProcessId", ctypes.c_size_t),
    ]


class _WindowsSupervisorProcessBackend:
    EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    CREATE_UNICODE_ENVIRONMENT = 0x00000400
    CREATE_NO_WINDOW = 0x08000000
    PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Detached Windows supervisor launch is Windows-only.")
        self._k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._nt = ctypes.WinDLL("ntdll")
        self._bind(self._k, "InitializeProcThreadAttributeList",
                   [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.POINTER(ctypes.c_size_t)], ctypes.c_int)
        self._bind(self._k, "UpdateProcThreadAttribute",
                   [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_size_t, ctypes.c_void_p,
                    ctypes.c_size_t, ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int)
        self._bind(self._k, "CreateProcessW",
                   [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
                    ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_wchar_p,
                    ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION)], ctypes.c_int)
        self._bind(self._k, "GetProcessId", [ctypes.c_void_p], ctypes.c_ulong)
        self._bind(self._k, "GetExitCodeProcess",
                   [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)], ctypes.c_int)
        self._bind(self._k, "CloseHandle", [ctypes.c_void_p], ctypes.c_int)
        self._bind(self._k, "DeleteProcThreadAttributeList", [ctypes.c_void_p], None)
        self._bind(self._k, "TerminateProcess", [ctypes.c_void_p, ctypes.c_uint], ctypes.c_int)
        self._bind(self._k, "WaitForSingleObject", [ctypes.c_void_p, ctypes.c_ulong], ctypes.c_ulong)
        self._bind(self._nt, "NtQueryInformationProcess",
                   [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong,
                    ctypes.POINTER(ctypes.c_ulong)], ctypes.c_long)

    @staticmethod
    def _bind(library: Any, name: str, args: list[Any], result: Any) -> None:
        fn = getattr(library, name)
        fn.argtypes, fn.restype = args, result

    @staticmethod
    def _raise(operation: str) -> None:
        code = ctypes.get_last_error()
        raise OSError(code, f"{operation} failed", None, code)

    def create_process(self, command: list[str], cwd: str, env: dict[str, str],
                       inherited_handles: tuple[int, int]) -> tuple[int, int]:
        attr_size = ctypes.c_size_t()
        self._k.InitializeProcThreadAttributeList(None, 1, 0, ctypes.byref(attr_size))
        if attr_size.value <= 0 or attr_size.value > 1_048_576:
            raise WindowsSupervisorLaunchError("Windows returned an invalid process-attribute-list size.")
        attr_buffer = ctypes.create_string_buffer(attr_size.value)
        attr = ctypes.cast(attr_buffer, ctypes.c_void_p)
        initialized = False
        info = _PROCESS_INFORMATION()
        created = False
        try:
            if not self._k.InitializeProcThreadAttributeList(attr, 1, 0, ctypes.byref(attr_size)):
                self._raise("InitializeProcThreadAttributeList")
            initialized = True
            handle_list = (ctypes.c_void_p * 2)(*inherited_handles)
            if not self._k.UpdateProcThreadAttribute(
                attr, 0, self.PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                ctypes.byref(handle_list), ctypes.sizeof(handle_list), None, None,
            ):
                self._raise("UpdateProcThreadAttribute")
            startup = _STARTUPINFOEX()
            startup.cb = ctypes.sizeof(_STARTUPINFOEX)
            startup.lpAttributeList = attr
            env_text = "\0".join(
                f"{key}={value}" for key, value in sorted(env.items(), key=lambda item: item[0].casefold())
            ) + "\0\0"
            env_block = ctypes.create_unicode_buffer(env_text)
            command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            flags = self.EXTENDED_STARTUPINFO_PRESENT | self.CREATE_UNICODE_ENVIRONMENT | self.CREATE_NO_WINDOW
            if not self._k.CreateProcessW(
                command[0], command_line, None, None, True, flags,
                env_block, cwd, ctypes.byref(startup), ctypes.byref(info),
            ):
                self._raise("CreateProcessW(supervisor)")
            created = True
            if not self._k.CloseHandle(info.hThread):
                self._raise("CloseHandle(supervisor thread)")
            info.hThread = None
            # Use the retained process handle as the authority for the PID.
            # PROCESS_INFORMATION is still checked to catch ABI/layout drift.
            actual_pid = int(self._k.GetProcessId(info.hProcess))
            if actual_pid <= 0:
                self._raise("GetProcessId(supervisor)")
            if actual_pid != int(info.dwProcessId):
                raise WindowsSupervisorLaunchError(
                    "CreateProcessW PID disagrees with GetProcessId "
                    f"(process_information_pid={int(info.dwProcessId)}, handle_pid={actual_pid})."
                )
            return int(info.hProcess), actual_pid
        except BaseException:
            if created:
                self._k.TerminateProcess(info.hProcess, 1)
                self._k.CloseHandle(info.hThread)
                self._k.CloseHandle(info.hProcess)
            raise
        finally:
            if initialized:
                self._k.DeleteProcThreadAttributeList(attr)

    def parent_pid(self, process_handle: int) -> int:
        info = _PROCESS_BASIC_INFORMATION()
        returned = ctypes.c_ulong()
        status = self._nt.NtQueryInformationProcess(
            process_handle, 0, ctypes.byref(info), ctypes.sizeof(info), ctypes.byref(returned),
        )
        if status < 0:
            raise WindowsSupervisorLaunchError("Could not query launched supervisor parent identity.")
        return int(info.InheritedFromUniqueProcessId)

    def exit_code(self, process_handle: int) -> int:
        code = ctypes.c_ulong()
        if not self._k.GetExitCodeProcess(process_handle, ctypes.byref(code)):
            self._raise("GetExitCodeProcess(supervisor)")
        return int(code.value)

    def wait_process(self, process_handle: int, timeout_ms: int) -> bool:
        result = self._k.WaitForSingleObject(process_handle, timeout_ms)
        if result == 0:
            return True
        if result == 0x00000102:
            return False
        self._raise("WaitForSingleObject(supervisor)")

    def terminate(self, process_handle: int) -> None:
        if not self._k.TerminateProcess(process_handle, 1):
            self._raise("TerminateProcess(supervisor)")

    def close_process(self, process_handle: int) -> None:
        if not self._k.CloseHandle(process_handle):
            self._raise("CloseHandle(supervisor process)")
