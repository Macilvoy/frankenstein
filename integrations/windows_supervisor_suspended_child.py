"""Windows child creation suspended inside a kill-on-close Job Object.

This primitive is intentionally separate from subprocess.Popen: the child
cannot execute until the caller has durably written its immutable manifest and
initial journal record. The supervisor owns the Job Object handle; closing it
terminates every process still assigned to the job.
"""
from __future__ import annotations

import ctypes
import os
import re
import subprocess
import threading
import time
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


class WindowsSuspendedChildError(RuntimeError):
    """A suspended child could not be created or controlled safely."""


class WindowsSuspendedChildProcess:
    """Own a suspended process, its redirected output, and its Job Object."""

    def __init__(self, backend: Any, handles: tuple[int, int, int, int, int],
                 stdout: Any, stderr: Any, pid: int) -> None:
        self._backend = backend
        self._process_handle, self._thread_handle, self._job_handle, _, _ = handles
        self._stdout, self._stderr, self._pid = stdout, stderr, pid
        self._lock = threading.RLock()
        self._resumed = False
        self._closed = False
        self._exit_code: int | None = None

    @classmethod
    def create_suspended(
        cls, command: Sequence[str], *, cwd: str | Path,
        environment: Mapping[str, str], backend: Any | None = None,
        appcontainer_sid: str | None = None,
    ) -> "WindowsSuspendedChildProcess":
        """Create the child suspended and assign it to a kill-on-close job.

        No user code can run before resume(). On any failure after process
        creation, the backend terminates the suspended child before returning.
        """
        if os.name != "nt" and backend is None:
            raise OSError("Suspended Windows child creation is Windows-only.")
        if isinstance(command, (str, bytes)) or not isinstance(command, Sequence) or not command:
            raise ValueError("command must be a non-empty argument sequence")
        if any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in command):
            raise ValueError("command arguments must be non-empty strings without NUL")
        if not isinstance(cwd, (str, Path)) or not str(cwd):
            raise ValueError("cwd must be an explicit directory")
        if not isinstance(environment, Mapping):
            raise TypeError("environment must be a mapping")
        env: dict[str, str] = {}
        for key, value in environment.items():
            if (not isinstance(key, str) or not key or "=" in key or "\x00" in key
                    or not isinstance(value, str) or "\x00" in value):
                raise ValueError("environment contains an invalid entry")
            env[key] = value
        if appcontainer_sid is not None:
            if (not isinstance(appcontainer_sid, str)
                    or not re.fullmatch(r"S-1-15-2-(?:[0-9]+-)*[0-9]+", appcontainer_sid)):
                raise ValueError("appcontainer_sid must be a valid package SID")
        api = backend or _WindowsSuspendedChildBackend()
        if appcontainer_sid is None:
            resources = api.create_suspended(list(command), str(cwd), env)
        else:
            resources = api.create_suspended(
                list(command), str(cwd), env, appcontainer_sid=appcontainer_sid,
            )
        try:
            process_handle, thread_handle, job_handle, stdout_handle, stderr_handle, pid = resources
            stdout = api.open_read_handle(stdout_handle)
            stderr = api.open_read_handle(stderr_handle)
            return cls(api, (process_handle, thread_handle, job_handle,
                             stdout_handle, stderr_handle), stdout, stderr, pid)
        except BaseException:
            api.abort_creation(resources)
            raise
        finally:
            env.clear()

    @property
    def pid(self) -> int:
        return self._pid

    @property
    def job_handle(self) -> int:
        """Borrowed worker-owned Job Object handle; never pass it to the child."""
        with self._lock:
            if self._closed:
                raise WindowsSuspendedChildError("Child ownership is already closed.")
            return self._job_handle

    @property
    def stdout(self) -> Any:
        return self._stdout

    @property
    def stderr(self) -> Any:
        return self._stderr

    @property
    def resumed(self) -> bool:
        return self._resumed

    @property
    def exit_code(self) -> int | None:
        return self._exit_code

    def resume(self) -> None:
        with self._lock:
            if self._closed:
                raise WindowsSuspendedChildError("Child ownership is already closed.")
            if self._resumed:
                raise WindowsSuspendedChildError("Suspended child can be resumed only once.")
            try:
                self._backend.resume(self._thread_handle)
            except Exception as exc:
                self._backend.terminate(self._process_handle)
                raise WindowsSuspendedChildError("Could not resume the suspended child.") from exc
            self._resumed = True

    def poll_exit_code(self) -> int | None:
        with self._lock:
            if self._closed:
                return self._exit_code
            code = self._backend.poll(self._process_handle)
            if code is not None:
                self._exit_code = code
            return code

    def wait(self, timeout: float | None = None) -> int:
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 0):
            raise ValueError("timeout must be non-negative")
        with self._lock:
            if self._closed:
                if self._exit_code is None:
                    raise WindowsSuspendedChildError("Closed child has no confirmed exit code.")
                return self._exit_code
            handle = self._process_handle
        try:
            code = self._backend.wait(handle, timeout)
        except TimeoutError:
            raise
        except Exception as exc:
            raise WindowsSuspendedChildError("Could not confirm child process exit.") from exc
        with self._lock:
            self._exit_code = code
        return code

    def terminate(self) -> int:
        with self._lock:
            if self._closed:
                if self._exit_code is None:
                    raise WindowsSuspendedChildError("Child ownership is already closed.")
                return self._exit_code
            handle = self._process_handle
        try:
            self._backend.terminate(handle)
            return self.wait(10.0)
        except Exception as exc:
            if isinstance(exc, WindowsSuspendedChildError):
                raise
            raise WindowsSuspendedChildError("Could not terminate the supervised child.") from exc

    def cancel(self) -> int:
        """Terminate the owned child through its retained process handle."""
        return self.terminate()

    def close(self) -> None:
        """Close the Job Object first (terminating live members), then handles."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            job, process, thread = self._job_handle, self._process_handle, self._thread_handle
        error: Exception | None = None
        try:
            self._backend.close_job(job)
        except Exception as exc:
            error = exc
            # If kill-on-close could not be confirmed, make a best-effort
            # termination through the still-owned process handle.
            try:
                self._backend.terminate(process)
            except Exception as terminate_exc:
                error = WindowsSuspendedChildError(
                    "Job closure failed and direct child termination also failed."
                )
                error.__cause__ = terminate_exc
        try:
            self._exit_code = self._backend.wait(process, 10.0)
        except Exception as exc:
            error = error or exc
        for stream in (self._stdout, self._stderr):
            try:
                stream.close()
            except Exception as exc:
                error = error or exc
        for handle in (thread, process):
            try:
                self._backend.close_handle(handle)
            except Exception as exc:
                error = error or exc
        if error is not None:
            raise WindowsSuspendedChildError("Could not close suspended child ownership safely.") from error

    def __enter__(self) -> "WindowsSuspendedChildProcess":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()


# The native backend uses an explicit inherited-handle list. No unrelated
# inheritable handle in the supervisor is passed to the harness process.
class _SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", ctypes.c_ulong), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", ctypes.c_int)]


class _STARTUPINFO(ctypes.Structure):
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
    ]


class _STARTUPINFOEX(ctypes.Structure):
    _fields_ = [("StartupInfo", _STARTUPINFO), ("lpAttributeList", ctypes.c_void_p)]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", ctypes.c_ulong), ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", ctypes.c_ulong),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", ctypes.c_ulong),
        ("SchedulingClass", ctypes.c_ulong),
    ]


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [("ReadOperationCount", ctypes.c_ulonglong), ("WriteOperationCount", ctypes.c_ulonglong),
                ("OtherOperationCount", ctypes.c_ulonglong), ("ReadTransferCount", ctypes.c_ulonglong),
                ("WriteTransferCount", ctypes.c_ulonglong), ("OtherTransferCount", ctypes.c_ulonglong)]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ("IoInfo", _IO_COUNTERS), ("ProcessMemoryLimit", ctypes.c_size_t),
                ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                ("PeakJobMemoryUsed", ctypes.c_size_t)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [("hProcess", ctypes.c_void_p), ("hThread", ctypes.c_void_p),
                ("dwProcessId", ctypes.c_ulong), ("dwThreadId", ctypes.c_ulong)]


class _SID_AND_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", ctypes.c_ulong)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.POINTER(_SID_AND_ATTRIBUTES)),
        ("CapabilityCount", ctypes.c_ulong),
        ("Reserved", ctypes.c_ulong),
    ]


class _WindowsSuspendedChildBackend:
    CREATE_SUSPENDED = 0x00000004
    CREATE_NEW_PROCESS_GROUP = 0x00000200
    CREATE_UNICODE_ENVIRONMENT = 0x00000400
    EXTENDED_STARTUPINFO_PRESENT = 0x00080000
    STARTF_USESTDHANDLES = 0x00000100
    PROC_THREAD_ATTRIBUTE_HANDLE_LIST = 0x00020002
    PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
    HANDLE_FLAG_INHERIT = 0x00000001
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
    JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
    WAIT_OBJECT_0 = 0
    WAIT_TIMEOUT = 0x00000102
    INFINITE = 0xFFFFFFFF
    STILL_ACTIVE = 259
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    FILE_ATTRIBUTE_NORMAL = 0x80

    def __init__(self) -> None:
        if os.name != "nt":
            raise OSError("Native Windows APIs are unavailable.")
        self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        self._bind("CreateJobObjectW", [ctypes.c_void_p, ctypes.c_wchar_p], ctypes.c_void_p)
        self._bind("SetInformationJobObject", [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong], ctypes.c_int)
        self._bind("AssignProcessToJobObject", [ctypes.c_void_p, ctypes.c_void_p], ctypes.c_int)
        self._bind("CreatePipe", [ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
                                  ctypes.POINTER(_SECURITY_ATTRIBUTES), ctypes.c_ulong], ctypes.c_int)
        self._bind("CreateFileW", [ctypes.c_wchar_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p,
                                   ctypes.c_ulong, ctypes.c_ulong, ctypes.c_void_p], ctypes.c_void_p)
        self._bind("SetHandleInformation", [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong], ctypes.c_int)
        self._bind("InitializeProcThreadAttributeList", [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong,
                                                          ctypes.POINTER(ctypes.c_size_t)], ctypes.c_int)
        self._bind("UpdateProcThreadAttribute", [ctypes.c_void_p, ctypes.c_ulong, ctypes.c_size_t,
                                                  ctypes.c_void_p, ctypes.c_size_t, ctypes.c_void_p,
                                                  ctypes.c_void_p], ctypes.c_int)
        self._bind("CreateProcessW", [ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p,
                                      ctypes.c_int, ctypes.c_ulong, ctypes.c_void_p, ctypes.c_wchar_p,
                                      ctypes.c_void_p, ctypes.POINTER(_PROCESS_INFORMATION)], ctypes.c_int)
        self._bind("ResumeThread", [ctypes.c_void_p], ctypes.c_ulong)
        self._bind("GetExitCodeProcess", [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)], ctypes.c_int)
        self._bind("WaitForSingleObject", [ctypes.c_void_p, ctypes.c_ulong], ctypes.c_ulong)
        self._bind("TerminateProcess", [ctypes.c_void_p, ctypes.c_uint], ctypes.c_int)
        self._bind("CloseHandle", [ctypes.c_void_p], ctypes.c_int)
        self._bind("DeleteProcThreadAttributeList", [ctypes.c_void_p], None)
        self._bind("OpenProcess", [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong], ctypes.c_void_p)
        self._bind("GetStdHandle", [ctypes.c_ulong], ctypes.c_void_p)
        self.a = ctypes.WinDLL("advapi32", use_last_error=True)
        self.a.ConvertStringSidToSidW.argtypes = [ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_void_p)]
        self.a.ConvertStringSidToSidW.restype = ctypes.c_int
        # LocalFree is exported by Kernel32, not Advapi32. ConvertStringSidToSidW
        # allocates with the LocalAlloc family, so release the returned SID
        # through the matching Kernel32 API.
        self._bind("LocalFree", [ctypes.c_void_p], ctypes.c_void_p)

    def _bind(self, name: str, args: list[Any], result: Any) -> None:
        fn = getattr(self.k, name)
        fn.argtypes, fn.restype = args, result

    @staticmethod
    def _raise(op: str) -> None:
        code = ctypes.get_last_error()
        raise OSError(code, f"{op} failed", None, code)

    def create_suspended(
        self, command: list[str], cwd: str, env: dict[str, str],
        *, appcontainer_sid: str | None = None,
    ) -> tuple[Any, ...]:
        job = self.k.CreateJobObjectW(None, None)
        if not job:
            self._raise("CreateJobObjectW")
        process_info = _PROCESS_INFORMATION()
        handles: list[int] = []
        attr_buffer = None
        attr_initialized = False
        process_created = False
        package_sid_pointer = ctypes.c_void_p()
        try:
            limits = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            limits.BasicLimitInformation.LimitFlags = self.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not self.k.SetInformationJobObject(job, self.JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
                                                   ctypes.byref(limits), ctypes.sizeof(limits)):
                self._raise("SetInformationJobObject")

            sa = _SECURITY_ATTRIBUTES(ctypes.sizeof(_SECURITY_ATTRIBUTES), None, 1)
            stdout_r, stdout_w = ctypes.c_void_p(), ctypes.c_void_p()
            stderr_r, stderr_w = ctypes.c_void_p(), ctypes.c_void_p()
            stdin = self.k.CreateFileW("NUL", self.GENERIC_READ, 0, ctypes.byref(sa),
                                       self.OPEN_EXISTING, self.FILE_ATTRIBUTE_NORMAL, None)
            if not stdin or stdin == ctypes.c_void_p(-1).value:
                self._raise("CreateFileW(NUL)")
            handles.append(int(stdin))
            for read_h, write_h in ((stdout_r, stdout_w), (stderr_r, stderr_w)):
                if not self.k.CreatePipe(ctypes.byref(read_h), ctypes.byref(write_h), ctypes.byref(sa), 0):
                    self._raise("CreatePipe")
                handles.extend((int(read_h.value), int(write_h.value)))
                if not self.k.SetHandleInformation(read_h, self.HANDLE_FLAG_INHERIT, 0):
                    self._raise("SetHandleInformation")
            size = ctypes.c_size_t()
            attribute_count = 2 if appcontainer_sid is not None else 1
            self.k.InitializeProcThreadAttributeList(None, attribute_count, 0, ctypes.byref(size))
            attr_buffer = ctypes.create_string_buffer(size.value)
            attr = ctypes.cast(attr_buffer, ctypes.c_void_p)
            if not self.k.InitializeProcThreadAttributeList(attr, attribute_count, 0, ctypes.byref(size)):
                self._raise("InitializeProcThreadAttributeList")
            attr_initialized = True
            inherited = (ctypes.c_void_p * 3)(stdin, stdout_w.value, stderr_w.value)
            if not self.k.UpdateProcThreadAttribute(attr, 0, self.PROC_THREAD_ATTRIBUTE_HANDLE_LIST,
                                                     ctypes.byref(inherited), ctypes.sizeof(inherited), None, None):
                self._raise("UpdateProcThreadAttribute(handle list)")
            if appcontainer_sid is not None:
                if not self.a.ConvertStringSidToSidW(
                    appcontainer_sid, ctypes.byref(package_sid_pointer),
                ):
                    self._raise("ConvertStringSidToSidW(AppContainer)")
                security_capabilities = _SECURITY_CAPABILITIES(
                    package_sid_pointer, None, 0, 0,
                )
                if not self.k.UpdateProcThreadAttribute(
                    attr, 0, self.PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
                    ctypes.byref(security_capabilities),
                    ctypes.sizeof(security_capabilities), None, None,
                ):
                    self._raise("UpdateProcThreadAttribute(security capabilities)")
            startup = _STARTUPINFOEX()
            startup.StartupInfo.cb = ctypes.sizeof(_STARTUPINFOEX)
            startup.StartupInfo.dwFlags = self.STARTF_USESTDHANDLES
            startup.StartupInfo.hStdInput = stdin
            startup.StartupInfo.hStdOutput = stdout_w
            startup.StartupInfo.hStdError = stderr_w
            startup.lpAttributeList = attr
            env_text = "\0".join(f"{k}={v}" for k, v in sorted(env.items(), key=lambda item: item[0].casefold())) + "\0\0"
            env_block = ctypes.create_unicode_buffer(env_text)
            command_line = ctypes.create_unicode_buffer(subprocess.list2cmdline(command))
            flags = (self.CREATE_SUSPENDED | self.CREATE_NEW_PROCESS_GROUP |
                     self.CREATE_UNICODE_ENVIRONMENT | self.EXTENDED_STARTUPINFO_PRESENT)
            if not self.k.CreateProcessW(command[0], command_line, None, None, True, flags,
                                         env_block, cwd, ctypes.byref(startup), ctypes.byref(process_info)):
                self._raise("CreateProcessW")
            process_created = True
            if not self.k.AssignProcessToJobObject(job, process_info.hProcess):
                self._raise("AssignProcessToJobObject")
            for handle in (stdin, stdout_w.value, stderr_w.value):
                if not self.k.CloseHandle(handle):
                    self._raise("CloseHandle(child pipe)")
                handles.remove(int(handle))
            # Keep only the parent-side read handles; transfer ownership to caller.
            handles.remove(int(stdout_r.value))
            handles.remove(int(stderr_r.value))
            return (int(process_info.hProcess), int(process_info.hThread), int(job),
                    int(stdout_r.value), int(stderr_r.value), int(process_info.dwProcessId))
        except BaseException:
            if process_created:
                self.k.TerminateProcess(process_info.hProcess, 1)
                self.k.WaitForSingleObject(process_info.hProcess, 10000)
                self.k.CloseHandle(process_info.hThread)
                self.k.CloseHandle(process_info.hProcess)
            self.k.CloseHandle(job)
            for handle in handles:
                self.k.CloseHandle(handle)
            raise
        finally:
            if attr_initialized and attr_buffer is not None:
                self.k.DeleteProcThreadAttributeList(ctypes.cast(attr_buffer, ctypes.c_void_p))
            if package_sid_pointer:
                self.k.LocalFree(package_sid_pointer)

    def open_read_handle(self, handle: int) -> Any:
        import msvcrt
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        return os.fdopen(fd, "rb", buffering=0)

    def abort_creation(self, resources: Any) -> None:
        process, thread, job, stdout_h, stderr_h, _pid = resources
        try:
            self.k.TerminateProcess(process, 1)
            self.k.WaitForSingleObject(process, 10000)
        finally:
            for handle in (stdout_h, stderr_h, thread, process, job):
                self.k.CloseHandle(handle)

    def resume(self, thread: int) -> None:
        previous = self.k.ResumeThread(thread)
        if previous == 0xFFFFFFFF:
            self._raise("ResumeThread")
        if previous != 1:
            raise WindowsSuspendedChildError("Primary thread was not in the expected suspended state.")

    def poll(self, process: int) -> int | None:
        code = ctypes.c_ulong()
        if not self.k.GetExitCodeProcess(process, ctypes.byref(code)):
            self._raise("GetExitCodeProcess")
        return None if code.value == self.STILL_ACTIVE else int(code.value)

    def wait(self, process: int, timeout: float | None) -> int:
        millis = self.INFINITE if timeout is None else min(int(timeout * 1000), 0xFFFFFFFE)
        result = self.k.WaitForSingleObject(process, millis)
        if result == self.WAIT_TIMEOUT:
            raise TimeoutError("Child process did not exit before timeout.")
        if result != self.WAIT_OBJECT_0:
            self._raise("WaitForSingleObject")
        code = ctypes.c_ulong()
        if not self.k.GetExitCodeProcess(process, ctypes.byref(code)):
            self._raise("GetExitCodeProcess")
        return int(code.value)

    def terminate(self, process: int) -> None:
        if not self.k.TerminateProcess(process, 1):
            code = ctypes.get_last_error()
            if code != 5:
                self._raise("TerminateProcess")

    def close_job(self, job: int) -> None:
        if not self.k.CloseHandle(job):
            self._raise("CloseHandle(job)")

    def close_handle(self, handle: int) -> None:
        if not self.k.CloseHandle(handle):
            self._raise("CloseHandle")
