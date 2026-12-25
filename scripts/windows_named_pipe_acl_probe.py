from __future__ import annotations

r"""Probe Windows named-pipe ACL isolation for one AppContainer package SID.

This opt-in diagnostic creates a temporary AppContainer and a named pipe whose
protected DACL grants access only to that package SID. It verifies that a
client process in the AppContainer connects, then verifies that a separate
same-user process outside the AppContainer is denied.

Run from PowerShell:
    .\.venv\Scripts\python.exe scripts\windows_named_pipe_acl_probe.py

The probe creates no persistent broker, registers no harness, and accesses no
credentials. It requires Windows PowerShell 5.1 to compile a tiny temporary
pipe-client executable; the temporary directory and AppContainer are removed.
"""

import ctypes
import json
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from ctypes import wintypes
from typing import Any

import windows_appcontainer_probe as appcontainer


CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
PIPE_ACCESS_DUPLEX = 0x00000003
PIPE_NOWAIT = 0x00000001
ERROR_ACCESS_DENIED = 5
TOKEN_QUERY = 0x0008
TOKEN_USER = 1
ERROR_PIPE_CONNECTED = 535
ERROR_PIPE_LISTENING = 536
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
STILL_ACTIVE = 259
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [
        ("nLength", wintypes.DWORD),
        ("lpSecurityDescriptor", ctypes.c_void_p),
        ("bInheritHandle", wintypes.BOOL),
    ]


def _configure_pipe_apis(kernel32: Any, advapi32: Any) -> None:
    kernel32.CreateNamedPipeW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(SECURITY_ATTRIBUTES),
    ]
    kernel32.CreateNamedPipeW.restype = wintypes.HANDLE
    kernel32.ConnectNamedPipe.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
    kernel32.ConnectNamedPipe.restype = wintypes.BOOL
    kernel32.DisconnectNamedPipe.argtypes = [wintypes.HANDLE]
    kernel32.DisconnectNamedPipe.restype = wintypes.BOOL
    kernel32.GetNamedPipeClientProcessId.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.ULONG),
    ]
    kernel32.GetNamedPipeClientProcessId.restype = wintypes.BOOL
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [
        wintypes.DWORD, wintypes.BOOL, wintypes.DWORD,
    ]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.GetExitCodeProcess.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL


def _compile_client(directory: str) -> str:
    powershell = shutil.which("powershell.exe")
    if not powershell:
        raise RuntimeError("Windows PowerShell 5.1 (powershell.exe) is required to compile the temporary pipe client")

    source_path = os.path.join(directory, "PipeAclProbeClient.cs")
    script_path = os.path.join(directory, "compile-client.ps1")
    executable_path = os.path.join(directory, "PipeAclProbeClient.exe")

    source = r"""
using System;
using System.Runtime.InteropServices;
using System.Threading;

internal static class PipeAclProbeClient
{
    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, SetLastError = true)]
    private static extern IntPtr CreateFile(
        string name, uint access, uint share, IntPtr security,
        uint creation, uint flags, IntPtr template);

    [DllImport("kernel32.dll", SetLastError = true)]
    private static extern bool CloseHandle(IntPtr handle);

    private static int Main(string[] args)
    {
        if (args.Length != 1) return 87;
        // Give the parent time to inspect this process token before the
        // connection attempt, especially for the expected-denial client.
        Thread.Sleep(1500);
        IntPtr handle = CreateFile(
            args[0], 0xC0000000, 0, IntPtr.Zero, 3, 0, IntPtr.Zero);
        if (handle == new IntPtr(-1))
            return Marshal.GetLastWin32Error();

        // Keep the connection alive long enough for the server to inspect
        // the kernel-reported client PID and its actual process token.
        Thread.Sleep(6000);
        CloseHandle(handle);
        return 0;
    }
}
"""
    script = r"""
param([string]$SourcePath, [string]$OutputPath)
$ErrorActionPreference = 'Stop'
Add-Type -Path $SourcePath -OutputAssembly $OutputPath -OutputType ConsoleApplication
"""
    with open(source_path, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(source)
    with open(script_path, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(script)

    completed = subprocess.run(
        [
            powershell, "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", script_path,
            source_path, executable_path,
        ],
        capture_output=True, text=True, timeout=45, check=False,
    )
    if completed.returncode != 0 or not os.path.isfile(executable_path):
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(
            "PowerShell could not compile the temporary named-pipe client"
            + (f": {detail[-1200:]}" if detail else "")
        )
    return executable_path


def _grant_appcontainer_read_execute(directory: str, package_sid: str) -> None:
    icacls = shutil.which("icacls.exe")
    if not icacls:
        raise RuntimeError("icacls.exe is required to grant the temporary AppContainer client read/execute access")
    completed = subprocess.run(
        [icacls, directory, "/grant", f"*{package_sid}:(OI)(CI)(RX)", "/T", "/C"],
        capture_output=True, text=True, timeout=20, check=False,
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip()
        raise RuntimeError(
            "Could not grant the temporary AppContainer client read/execute access"
            + (f": {detail[-1000:]}" if detail else "")
        )


def _current_user_sid(kernel32: Any, advapi32: Any) -> str:
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(
        kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token),
    ):
        raise appcontainer._last_error("OpenProcessToken(current user)")
    try:
        returned = wintypes.DWORD()
        advapi32.GetTokenInformation(
            token, TOKEN_USER, None, 0, ctypes.byref(returned),
        )
        if not returned.value:
            raise appcontainer._last_error("GetTokenInformation(TokenUser size)")
        buffer = ctypes.create_string_buffer(returned.value)
        if not advapi32.GetTokenInformation(
            token, TOKEN_USER, buffer, returned.value, ctypes.byref(returned),
        ):
            raise appcontainer._last_error("GetTokenInformation(TokenUser)")
        sid_pointer = ctypes.cast(
            buffer, ctypes.POINTER(ctypes.c_void_p),
        ).contents.value
        if not sid_pointer:
            raise RuntimeError("Current process token did not expose a user SID")
        return appcontainer._sid_to_text(advapi32, kernel32, sid_pointer)
    finally:
        kernel32.CloseHandle(token)


def _create_pipe(
    kernel32: Any, advapi32: Any, pipe_name: str,
    user_sid: str, package_sid: str,
) -> tuple[wintypes.HANDLE, ctypes.c_void_p]:
    # AppContainer access requires both the normal user SID and the unique
    # package SID. The user ACE means a same-user process may open the pipe;
    # the trusted server must reject it after checking the actual token and
    # Job Object membership, before it parses or dispatches any request.
    # The low-integrity label admits the AppContainer client's low IL.
    sddl = (
        f"D:P(A;;GA;;;{user_sid})(A;;GA;;;{package_sid})"
        f"S:(ML;;NW;;;LW)"
    )
    descriptor = ctypes.c_void_p()
    descriptor_size = wintypes.DWORD()
    if not advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), ctypes.byref(descriptor_size),
    ):
        raise appcontainer._last_error(
            "ConvertStringSecurityDescriptorToSecurityDescriptorW",
        )
    attributes = SECURITY_ATTRIBUTES(
        nLength=ctypes.sizeof(SECURITY_ATTRIBUTES),
        lpSecurityDescriptor=descriptor,
        bInheritHandle=False,
    )
    pipe = kernel32.CreateNamedPipeW(
        pipe_name, PIPE_ACCESS_DUPLEX, PIPE_NOWAIT, 1,
        4096, 4096, 0, ctypes.byref(attributes),
    )
    if pipe == INVALID_HANDLE_VALUE or not pipe:
        kernel32.LocalFree(descriptor)
        raise appcontainer._last_error("CreateNamedPipeW")
    return pipe, descriptor


def _wait_for_connection(kernel32: Any, pipe: wintypes.HANDLE, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ctypes.set_last_error(0)
        if kernel32.ConnectNamedPipe(pipe, None):
            return True
        error = ctypes.get_last_error()
        if error == ERROR_PIPE_CONNECTED:
            return True
        if error != ERROR_PIPE_LISTENING:
            raise appcontainer._last_error("ConnectNamedPipe")
        time.sleep(0.025)
    return False


def run_probe() -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("This probe is supported only on Windows")

    kernel32, userenv, advapi32 = appcontainer._configure_signatures()
    _configure_pipe_apis(kernel32, advapi32)

    profile_name = "FrankPipe-" + uuid.uuid4().hex[:24]
    profile_sid = ctypes.c_void_p()
    profile_created = False
    pipe = wintypes.HANDLE()
    security_descriptor = ctypes.c_void_p()
    process_info = appcontainer.PROCESS_INFORMATION()
    job = wintypes.HANDLE()
    attribute_buffer = None
    attribute_initialized = False
    same_user_process: subprocess.Popen[Any] | None = None
    checks: dict[str, Any] = {}
    errors: list[str] = []
    temporary_directory: str | None = None

    try:
        hr = userenv.CreateAppContainerProfile(
            profile_name, "Frankenstein named-pipe ACL probe",
            "Temporary named-pipe ACL isolation diagnostic",
            None, 0, ctypes.byref(profile_sid),
        )
        if hr < 0:
            raise appcontainer._hresult_error("CreateAppContainerProfile", hr)
        profile_created = True
        package_sid = appcontainer._sid_to_text(
            advapi32, kernel32, profile_sid.value,
        )
        checks["profile_created"] = True
        checks["package_sid"] = package_sid

        temporary_directory = tempfile.mkdtemp(prefix="frank-pipe-acl-")
        client_executable = _compile_client(temporary_directory)
        _grant_appcontainer_read_execute(temporary_directory, package_sid)
        checks["temporary_client_compiled"] = True
        checks["appcontainer_client_file_access_granted"] = True

        # The trusted server is a full-trust process and the AppContainer
        # is its isolated client. Use the session's ordinary pipe namespace;
        # LOCAL\ resolution from the lowbox client did not resolve this
        # full-trust server's pipe on the target Windows installation.
        pipe_name = rf"\\.\pipe\FrankAcl-{uuid.uuid4().hex}"
        user_sid = _current_user_sid(kernel32, advapi32)
        checks["current_user_sid"] = user_sid
        pipe, security_descriptor = _create_pipe(
            kernel32, advapi32, pipe_name, user_sid, package_sid,
        )
        checks["protected_pipe_dacl_created"] = True
        checks["pipe_dacl_user_and_package_sid"] = True
        checks["pipe_low_integrity_mandatory_label"] = True

        required = ctypes.c_size_t()
        kernel32.InitializeProcThreadAttributeList(
            None, 1, 0, ctypes.byref(required),
        )
        attribute_buffer = ctypes.create_string_buffer(required.value)
        if not kernel32.InitializeProcThreadAttributeList(
            attribute_buffer, 1, 0, ctypes.byref(required),
        ):
            raise appcontainer._last_error("InitializeProcThreadAttributeList")
        attribute_initialized = True
        security = appcontainer.SECURITY_CAPABILITIES(
            AppContainerSid=profile_sid.value,
            Capabilities=None,
            CapabilityCount=0,
            Reserved=0,
        )
        if not kernel32.UpdateProcThreadAttribute(
            attribute_buffer, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            ctypes.byref(security), ctypes.sizeof(security), None, None,
        ):
            raise appcontainer._last_error("UpdateProcThreadAttribute(SecurityCapabilities)")

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise appcontainer._last_error("CreateJobObjectW")
        limits = appcontainer.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits), ctypes.sizeof(limits),
        ):
            raise appcontainer._last_error("SetInformationJobObject")

        startup = appcontainer.STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(appcontainer.STARTUPINFOEXW)
        startup.lpAttributeList = ctypes.cast(attribute_buffer, ctypes.c_void_p)
        command_line = ctypes.create_unicode_buffer(
            subprocess.list2cmdline([client_executable, pipe_name]),
        )
        if not kernel32.CreateProcessW(
            client_executable, command_line, None, None, False,
            CREATE_SUSPENDED | CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT,
            None, None,
            ctypes.cast(
                ctypes.byref(startup),
                ctypes.POINTER(appcontainer.STARTUPINFOW),
            ),
            ctypes.byref(process_info),
        ):
            raise appcontainer._last_error("CreateProcessW(AppContainer pipe client)")
        checks["appcontainer_client_created_suspended"] = True

        if not kernel32.AssignProcessToJobObject(job, process_info.hProcess):
            raise appcontainer._last_error("AssignProcessToJobObject")
        checks["appcontainer_client_assigned_to_job"] = True

        in_job = wintypes.BOOL()
        if not kernel32.IsProcessInJob(
            process_info.hProcess, job, ctypes.byref(in_job),
        ):
            raise appcontainer._last_error("IsProcessInJob")
        checks["appcontainer_client_in_expected_job"] = bool(in_job.value)
        if not in_job.value:
            raise RuntimeError("AppContainer client was not in the expected Job Object")

        resume_result = kernel32.ResumeThread(process_info.hThread)
        if resume_result == 0xFFFFFFFF:
            raise appcontainer._last_error("ResumeThread(AppContainer client)")
        if resume_result != 1:
            raise RuntimeError(
                f"Unexpected AppContainer client suspend count: {resume_result}",
            )
        checks["appcontainer_client_resumed"] = True

        if not _wait_for_connection(kernel32, pipe, 10.0):
            client_exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(
                process_info.hProcess, ctypes.byref(client_exit_code),
            ):
                raise appcontainer._last_error(
                    "GetExitCodeProcess(AppContainer pipe client after connection timeout)",
                )
            checks["appcontainer_client_exit_code"] = int(client_exit_code.value)
            if client_exit_code.value == STILL_ACTIVE:
                raise RuntimeError(
                    "AppContainer client remained running but did not connect within 10 seconds"
                )
            raise RuntimeError(
                "AppContainer client exited before connecting to the package-SID pipe "
                f"(exit code {client_exit_code.value}, "
                f"0x{client_exit_code.value:08X})"
            )
        checks["appcontainer_client_connected"] = True

        client_pid = wintypes.ULONG()
        if not kernel32.GetNamedPipeClientProcessId(pipe, ctypes.byref(client_pid)):
            raise appcontainer._last_error("GetNamedPipeClientProcessId(AppContainer)")
        checks["appcontainer_client_pid_matches_launched_process"] = (
            client_pid.value == process_info.dwProcessId
        )
        if client_pid.value != process_info.dwProcessId:
            raise RuntimeError("Named-pipe client PID did not match the launched AppContainer process")

        client_process = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, client_pid.value,
        )
        if not client_process:
            raise appcontainer._last_error("OpenProcess(AppContainer pipe client)")
        try:
            is_container, actual_sid = appcontainer._read_appcontainer_identity(
                kernel32, advapi32, client_process,
            )
        finally:
            kernel32.CloseHandle(client_process)
        checks["server_verified_client_is_appcontainer"] = is_container
        checks["server_verified_client_package_sid"] = actual_sid
        checks["server_verified_client_sid_matches_pipe_acl"] = (
            is_container and actual_sid == package_sid
        )
        if not is_container or actual_sid != package_sid:
            raise RuntimeError("Server-side token inspection did not match the pipe's authorized package SID")

        if not kernel32.DisconnectNamedPipe(pipe):
            raise appcontainer._last_error("DisconnectNamedPipe(AppContainer client)")
        checks["appcontainer_connection_disconnected"] = True

        # Re-arm this pipe instance for the same-user peer test. In
        # nonblocking mode, the first call after disconnect may return true
        # to mark the instance ready; later calls report ERROR_PIPE_LISTENING.
        ctypes.set_last_error(0)
        if kernel32.ConnectNamedPipe(pipe, None):
            # In PIPE_NOWAIT mode, the first successful call after
            # DisconnectNamedPipe rearms the instance; it does not mean a
            # client has connected.
            checks["pipe_rearmed_for_negative_test"] = True
        else:
            listen_error = ctypes.get_last_error()
            if listen_error != ERROR_PIPE_LISTENING:
                raise appcontainer._last_error("ConnectNamedPipe(negative-test rearm)")
            checks["pipe_rearmed_for_negative_test"] = True

        # A same-user process can pass the pipe's user-SID access check.
        # The trusted server must reject it using the kernel-reported process
        # token and Job Object membership before any request is dispatched.
        same_user_process = subprocess.Popen(
            [client_executable, pipe_name],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        checks["same_user_client_is_separate_process"] = (
            same_user_process.pid != os.getpid()
        )
        if not _wait_for_connection(kernel32, pipe, 10.0):
            raise RuntimeError(
                "Same-user negative-test client did not reach the pipe for server-side identity rejection"
            )
        checks["same_user_non_appcontainer_connected_to_pipe"] = True

        client_pid = wintypes.ULONG()
        if not kernel32.GetNamedPipeClientProcessId(pipe, ctypes.byref(client_pid)):
            raise appcontainer._last_error("GetNamedPipeClientProcessId(same-user client)")
        checks["same_user_client_pid_matches_launched_process"] = (
            client_pid.value == same_user_process.pid
        )
        if client_pid.value != same_user_process.pid:
            raise RuntimeError("Same-user pipe client PID did not match the launched process")

        normal_process_handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, client_pid.value,
        )
        if not normal_process_handle:
            raise appcontainer._last_error("OpenProcess(same-user pipe client)")
        try:
            normal_is_container, normal_sid = appcontainer._read_appcontainer_identity(
                kernel32, advapi32, normal_process_handle,
            )
            normal_in_job = wintypes.BOOL()
            if not kernel32.IsProcessInJob(
                normal_process_handle, job, ctypes.byref(normal_in_job),
            ):
                raise appcontainer._last_error("IsProcessInJob(same-user client)")
        finally:
            kernel32.CloseHandle(normal_process_handle)

        checks["same_user_client_is_non_appcontainer"] = not normal_is_container
        checks["same_user_client_package_sid"] = normal_sid
        checks["same_user_client_in_expected_job"] = bool(normal_in_job.value)
        checks["same_user_non_appcontainer_rejected_by_server"] = (
            not normal_is_container
            and normal_sid != package_sid
            and not normal_in_job.value
        )
        if not checks["same_user_non_appcontainer_rejected_by_server"]:
            raise RuntimeError(
                "Same-user client did not fail the trusted server's AppContainer/package-SID/Job Object peer checks"
            )

        # No protocol bytes have been read or dispatched. Closing the server
        # end after the failed peer checks is the diagnostic's rejection.
        if not kernel32.DisconnectNamedPipe(pipe):
            raise appcontainer._last_error("DisconnectNamedPipe(rejected same-user client)")
        checks["same_user_peer_disconnected_before_dispatch"] = True

        try:
            normal_exit = same_user_process.wait(timeout=9.0)
        except subprocess.TimeoutExpired:
            same_user_process.kill()
            same_user_process.wait(timeout=3.0)
            raise RuntimeError("Rejected same-user client did not terminate within 9 seconds")
        checks["same_user_non_appcontainer_exit_code"] = normal_exit
        if normal_exit != 0:
            raise RuntimeError(
                f"Same-user client did not exit cleanly after server rejection (exit {normal_exit})"
            )

    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        if same_user_process is not None and same_user_process.poll() is None:
            same_user_process.kill()
            try:
                same_user_process.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                errors.append("Same-user client process did not terminate during cleanup")

        if process_info.hProcess:
            wait_result = kernel32.WaitForSingleObject(process_info.hProcess, 0)
            if wait_result == WAIT_TIMEOUT:
                kernel32.TerminateProcess(process_info.hProcess, 1)
                kernel32.WaitForSingleObject(process_info.hProcess, 5_000)
        if process_info.hThread:
            kernel32.CloseHandle(process_info.hThread)
        if process_info.hProcess:
            kernel32.CloseHandle(process_info.hProcess)
        if job:
            kernel32.CloseHandle(job)
        if attribute_initialized:
            kernel32.DeleteProcThreadAttributeList(attribute_buffer)
        if pipe:
            kernel32.DisconnectNamedPipe(pipe)
            kernel32.CloseHandle(pipe)
        if security_descriptor:
            kernel32.LocalFree(security_descriptor)
        if profile_created:
            hr = userenv.DeleteAppContainerProfile(profile_name)
            checks["profile_deleted"] = hr >= 0
            if hr < 0:
                errors.append(
                    f"DeleteAppContainerProfile failed with HRESULT 0x{hr & 0xFFFFFFFF:08X}",
                )
        if profile_sid.value:
            advapi32.FreeSid.argtypes = [ctypes.c_void_p]
            advapi32.FreeSid.restype = ctypes.c_void_p
            advapi32.FreeSid(profile_sid)
        if temporary_directory:
            try:
                shutil.rmtree(temporary_directory)
                checks["temporary_client_files_deleted"] = True
            except OSError as exc:
                checks["temporary_client_files_deleted"] = False
                errors.append(f"Temporary client cleanup failed: {type(exc).__name__}: {exc}")

    required_checks = (
        "profile_created",
        "temporary_client_compiled",
        "appcontainer_client_file_access_granted",
        "protected_pipe_dacl_created",
        "pipe_dacl_user_and_package_sid",
        "pipe_low_integrity_mandatory_label",
        "appcontainer_client_created_suspended",
        "appcontainer_client_assigned_to_job",
        "appcontainer_client_in_expected_job",
        "appcontainer_client_resumed",
        "appcontainer_client_connected",
        "appcontainer_client_pid_matches_launched_process",
        "server_verified_client_is_appcontainer",
        "server_verified_client_sid_matches_pipe_acl",
        "appcontainer_connection_disconnected",
        "pipe_rearmed_for_negative_test",
        "same_user_client_is_separate_process",
        "same_user_non_appcontainer_connected_to_pipe",
        "same_user_client_pid_matches_launched_process",
        "same_user_client_is_non_appcontainer",
        "same_user_non_appcontainer_rejected_by_server",
        "same_user_peer_disconnected_before_dispatch",
        "profile_deleted",
        "temporary_client_files_deleted",
    )
    return {
        "probe": "windows_named_pipe_appcontainer_acl",
        "profile_name": profile_name,
        "checks": checks,
        "errors": errors,
        "passed": not errors and all(checks.get(key) is True for key in required_checks),
        "scope": (
            "Named-pipe peer-identity diagnostic only. Verifies the AppContainer "
            "package SID can connect and the server rejects a same-user non-"
            "AppContainer peer using the kernel-reported PID, actual token, and "
            "Job Object membership before request dispatch. The same-user process "
            "may pass the initial user-SID pipe ACL. Does not test harness "
            "compatibility, production broker protocol, helper-process policy, "
            "or managed credential delivery."
        ),
    }


def main() -> int:
    if os.name != "nt":
        print(json.dumps({
            "probe": "windows_named_pipe_appcontainer_acl",
            "passed": False,
            "errors": ["This probe is supported only on Windows"],
        }, indent=2))
        return 2
    result = run_probe()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
