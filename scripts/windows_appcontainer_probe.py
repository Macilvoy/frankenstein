from __future__ import annotations

r"""Probe Windows AppContainer launch and Job Object primitives.

This is an opt-in diagnostic, not a production process launcher. It creates a
unique temporary AppContainer profile, starts Windows whoami.exe suspended in
that container, assigns it to a kill-on-job-close Job Object, inspects the
actual process token, resumes it, and removes the profile.

Run from PowerShell:
    .\.venv\Scripts\python.exe scripts\windows_appcontainer_probe.py

No harness is launched, no pipe is created, and no credentials are accessed.
"""

import ctypes
import json
import os
import uuid
from ctypes import wintypes
from typing import Any


CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
TOKEN_QUERY = 0x0008
TOKEN_IS_APP_CONTAINER = 29
TOKEN_APP_CONTAINER_SID = 31
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258


class SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_ = [
        ("AppContainerSid", ctypes.c_void_p),
        ("Capabilities", ctypes.c_void_p),
        ("CapabilityCount", wintypes.DWORD),
        ("Reserved", wintypes.DWORD),
    ]


class STARTUPINFOW(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class STARTUPINFOEXW(ctypes.Structure):
    _fields_ = [
        ("StartupInfo", STARTUPINFOW),
        ("lpAttributeList", ctypes.c_void_p),
    ]


class PROCESS_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


class IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class TOKEN_APPCONTAINER_INFORMATION(ctypes.Structure):
    _fields_ = [("TokenAppContainer", ctypes.c_void_p)]


def _configure_signatures() -> tuple[Any, Any, Any]:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    userenv = ctypes.WinDLL("userenv", use_last_error=True)
    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)

    userenv.CreateAppContainerProfile.argtypes = [
        wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.LPCWSTR,
        ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.CreateAppContainerProfile.restype = ctypes.c_long
    userenv.DeleteAppContainerProfile.argtypes = [wintypes.LPCWSTR]
    userenv.DeleteAppContainerProfile.restype = ctypes.c_long

    kernel32.InitializeProcThreadAttributeList.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    kernel32.InitializeProcThreadAttributeList.restype = wintypes.BOOL
    kernel32.UpdateProcThreadAttribute.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.c_size_t,
        ctypes.c_void_p, ctypes.c_void_p,
    ]
    kernel32.UpdateProcThreadAttribute.restype = wintypes.BOOL
    kernel32.DeleteProcThreadAttributeList.argtypes = [ctypes.c_void_p]
    kernel32.DeleteProcThreadAttributeList.restype = None
    kernel32.CreateProcessW.argtypes = [
        wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.BOOL, wintypes.DWORD, ctypes.c_void_p, wintypes.LPCWSTR,
        ctypes.POINTER(STARTUPINFOW), ctypes.POINTER(PROCESS_INFORMATION),
    ]
    kernel32.CreateProcessW.restype = wintypes.BOOL
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.IsProcessInJob.argtypes = [
        wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL),
    ]
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    kernel32.GetSystemDirectoryW.restype = wintypes.UINT

    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.ConvertSidToStringSidW.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR),
    ]
    advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p

    return kernel32, userenv, advapi32


def _last_error(stage: str) -> RuntimeError:
    code = ctypes.get_last_error()
    return RuntimeError(f"{stage} failed with WinError {code}: {ctypes.FormatError(code).strip()}")


def _hresult_error(stage: str, value: int) -> RuntimeError:
    return RuntimeError(f"{stage} failed with HRESULT 0x{value & 0xFFFFFFFF:08X}")


def _sid_to_text(advapi32: Any, kernel32: Any, sid: int) -> str:
    value = wintypes.LPWSTR()
    if not advapi32.ConvertSidToStringSidW(ctypes.c_void_p(sid), ctypes.byref(value)):
        raise _last_error("ConvertSidToStringSidW")
    try:
        return value.value
    finally:
        kernel32.LocalFree(ctypes.cast(value, ctypes.c_void_p))


def _read_appcontainer_identity(
    kernel32: Any, advapi32: Any, process: wintypes.HANDLE,
) -> tuple[bool, str]:
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(process, TOKEN_QUERY, ctypes.byref(token)):
        raise _last_error("OpenProcessToken")
    try:
        is_container = wintypes.DWORD()
        returned = wintypes.DWORD()
        if not advapi32.GetTokenInformation(
            token, TOKEN_IS_APP_CONTAINER, ctypes.byref(is_container),
            ctypes.sizeof(is_container), ctypes.byref(returned),
        ):
            raise _last_error("GetTokenInformation(TokenIsAppContainer)")
        if not is_container.value:
            return False, ""

        # TokenAppContainerSid returns TOKEN_APPCONTAINER_INFORMATION,
        # whose pointer refers to SID data owned by the returned buffer.
        # Query the required size first; a pointer-sized structure alone is
        # insufficient because Windows validates the complete SID payload.
        returned.value = 0
        advapi32.GetTokenInformation(
            token, TOKEN_APP_CONTAINER_SID, None, 0, ctypes.byref(returned),
        )
        required_size = returned.value
        if required_size < ctypes.sizeof(TOKEN_APPCONTAINER_INFORMATION):
            raise _last_error("GetTokenInformation(TokenAppContainerSid size)")

        info_buffer = ctypes.create_string_buffer(required_size)
        if not advapi32.GetTokenInformation(
            token, TOKEN_APP_CONTAINER_SID, info_buffer,
            required_size, ctypes.byref(returned),
        ):
            raise _last_error("GetTokenInformation(TokenAppContainerSid)")
        info = ctypes.cast(
            info_buffer, ctypes.POINTER(TOKEN_APPCONTAINER_INFORMATION),
        ).contents
        if not info.TokenAppContainer:
            raise RuntimeError("AppContainer token did not expose a package SID")
        return True, _sid_to_text(advapi32, kernel32, info.TokenAppContainer)
    finally:
        kernel32.CloseHandle(token)


def _system_executable(kernel32: Any) -> str:
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not length or length >= len(buffer):
        raise _last_error("GetSystemDirectoryW")
    path = os.path.join(buffer.value, "whoami.exe")
    if not os.path.isfile(path):
        raise RuntimeError("Windows system whoami.exe was not found")
    return path


def run_probe() -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("This probe is supported only on Windows")

    kernel32, userenv, advapi32 = _configure_signatures()
    profile_name = "FrankProbe-" + uuid.uuid4().hex[:24]
    profile_sid = ctypes.c_void_p()
    job = wintypes.HANDLE()
    process_info = PROCESS_INFORMATION()
    attribute_list = None
    attribute_list_initialized = False
    profile_created = False
    process_created = False
    checks: dict[str, Any] = {}
    errors: list[str] = []

    try:
        hr = userenv.CreateAppContainerProfile(
            profile_name, "Frankenstein isolation probe",
            "Temporary AppContainer compatibility probe",
            None, 0, ctypes.byref(profile_sid),
        )
        if hr < 0:
            raise _hresult_error("CreateAppContainerProfile", hr)
        profile_created = True
        checks["profile_created"] = True
        checks["profile_sid"] = _sid_to_text(
            advapi32, kernel32, profile_sid.value,
        )

        required = ctypes.c_size_t()
        kernel32.InitializeProcThreadAttributeList(
            None, 1, 0, ctypes.byref(required),
        )
        if not required.value:
            raise _last_error("InitializeProcThreadAttributeList(size)")
        attribute_list = ctypes.create_string_buffer(required.value)
        if not kernel32.InitializeProcThreadAttributeList(
            attribute_list, 1, 0, ctypes.byref(required),
        ):
            raise _last_error("InitializeProcThreadAttributeList")
        attribute_list_initialized = True

        security = SECURITY_CAPABILITIES(
            AppContainerSid=profile_sid.value,
            Capabilities=None,
            CapabilityCount=0,
            Reserved=0,
        )
        if not kernel32.UpdateProcThreadAttribute(
            attribute_list, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            ctypes.byref(security), ctypes.sizeof(security), None, None,
        ):
            raise _last_error("UpdateProcThreadAttribute(SecurityCapabilities)")
        checks["security_capabilities_attribute"] = True

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise _last_error("CreateJobObjectW")
        limits = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits), ctypes.sizeof(limits),
        ):
            raise _last_error("SetInformationJobObject")
        checks["kill_on_job_close_configured"] = True
        checks["breakaway_not_enabled"] = True

        executable = _system_executable(kernel32)
        command_line = ctypes.create_unicode_buffer(f'"{executable}" /all')
        startup = STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(STARTUPINFOEXW)
        startup.lpAttributeList = ctypes.cast(attribute_list, ctypes.c_void_p)
        process_info = PROCESS_INFORMATION()

        flags = CREATE_SUSPENDED | CREATE_NO_WINDOW | EXTENDED_STARTUPINFO_PRESENT
        if not kernel32.CreateProcessW(
            executable, command_line, None, None, False, flags, None, None,
            ctypes.cast(ctypes.byref(startup), ctypes.POINTER(STARTUPINFOW)),
            ctypes.byref(process_info),
        ):
            raise _last_error("CreateProcessW(AppContainer, suspended)")
        process_created = True
        checks["appcontainer_process_created_suspended"] = True

        if not kernel32.AssignProcessToJobObject(job, process_info.hProcess):
            raise _last_error("AssignProcessToJobObject")
        checks["assigned_to_job_before_resume"] = True

        in_job = wintypes.BOOL()
        if not kernel32.IsProcessInJob(
            process_info.hProcess, job, ctypes.byref(in_job),
        ):
            raise _last_error("IsProcessInJob")
        checks["process_in_expected_job"] = bool(in_job.value)
        if not in_job.value:
            raise RuntimeError("Process was not a member of the expected Job Object")

        is_container, actual_sid = _read_appcontainer_identity(
            kernel32, advapi32, process_info.hProcess,
        )
        checks["token_is_appcontainer"] = is_container
        checks["token_package_sid"] = actual_sid
        checks["token_sid_matches_profile"] = (
            actual_sid == checks["profile_sid"]
        )
        if not is_container or actual_sid != checks["profile_sid"]:
            raise RuntimeError("Launched process token did not match the requested AppContainer")

        resume_result = kernel32.ResumeThread(process_info.hThread)
        if resume_result == 0xFFFFFFFF:
            raise _last_error("ResumeThread")
        if resume_result != 1:
            raise RuntimeError(f"Unexpected prior suspend count: {resume_result}")
        checks["process_resumed"] = True

        wait_result = kernel32.WaitForSingleObject(process_info.hProcess, 10_000)
        checks["probe_process_exited"] = wait_result == WAIT_OBJECT_0
        if wait_result == WAIT_TIMEOUT:
            raise RuntimeError("whoami.exe did not exit within 10 seconds")
        if wait_result != WAIT_OBJECT_0:
            raise _last_error("WaitForSingleObject")
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(process_info.hProcess, ctypes.byref(exit_code)):
            raise _last_error("GetExitCodeProcess")
        checks["probe_exit_code"] = exit_code.value
        if exit_code.value != 0:
            raise RuntimeError(f"whoami.exe exited with code {exit_code.value}")

    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")
    finally:
        if process_created and process_info.hProcess:
            wait = kernel32.WaitForSingleObject(process_info.hProcess, 0)
            if wait == WAIT_TIMEOUT:
                kernel32.TerminateProcess(process_info.hProcess, 1)
                kernel32.WaitForSingleObject(process_info.hProcess, 5_000)
        if process_info.hThread:
            kernel32.CloseHandle(process_info.hThread)
        if process_info.hProcess:
            kernel32.CloseHandle(process_info.hProcess)
        if job:
            kernel32.CloseHandle(job)
        if attribute_list_initialized:
            kernel32.DeleteProcThreadAttributeList(attribute_list)
        if profile_created:
            hr = userenv.DeleteAppContainerProfile(profile_name)
            checks["profile_deleted"] = hr >= 0
            if hr < 0:
                errors.append(f"DeleteAppContainerProfile failed with HRESULT 0x{hr & 0xFFFFFFFF:08X}")
        if profile_sid.value:
            advapi32.FreeSid.argtypes = [ctypes.c_void_p]
            advapi32.FreeSid.restype = ctypes.c_void_p
            advapi32.FreeSid(profile_sid)

    return {
        "probe": "windows_appcontainer_job_object",
        "profile_name": profile_name,
        "checks": checks,
        "errors": errors,
        "passed": not errors and all(
            checks.get(key) is True for key in (
                "profile_created",
                "security_capabilities_attribute",
                "kill_on_job_close_configured",
                "breakaway_not_enabled",
                "appcontainer_process_created_suspended",
                "assigned_to_job_before_resume",
                "process_in_expected_job",
                "token_is_appcontainer",
                "token_sid_matches_profile",
                "process_resumed",
                "probe_process_exited",
                "profile_deleted",
            )
        ) and checks.get("probe_exit_code") == 0,
        "scope": (
            "Primitive launch/token/job probe only. Does not test harness "
            "compatibility, helper-process policy, named-pipe ACLs, or broker IPC."
        ),
    }


def main() -> int:
    if os.name != "nt":
        print(json.dumps({
            "probe": "windows_appcontainer_job_object",
            "passed": False,
            "errors": ["This probe is supported only on Windows"],
        }, indent=2))
        return 2
    result = run_probe()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
