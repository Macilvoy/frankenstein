from __future__ import annotations

r"""Run installed Hermes and Oh My Pi version commands in disposable AppContainers.

This is an opt-in Windows diagnostic, not a production launcher. Each harness
gets a fresh AppContainer with zero capabilities and a kill-on-close Job Object.
The process is created suspended, assigned to the Job Object, token-checked,
then resumed. No user environment, credentials, ACL changes, or project files
are supplied.

Run from PowerShell:
    .\.venv\Scripts\python.exe scripts\windows_harness_appcontainer_probe.py

The normal probe intentionally does not grant access to installation paths.
An opt-in internal diagnostic parameter can temporarily grant one fresh package
SID read/execute access to one selected directory and removes that grant during
cleanup. Only narrowly scoped compatibility commands are invoked.
"""

import ctypes
import json
import os
import subprocess
import uuid
from ctypes import wintypes
from typing import Any

import windows_appcontainer_probe as primitive


CREATE_SUSPENDED = 0x00000004
EXTENDED_STARTUPINFO_PRESENT = 0x00080000
CREATE_UNICODE_ENVIRONMENT = 0x00000400
CREATE_NO_WINDOW = 0x08000000
PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES = 0x00020009
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
JOB_OBJECT_BASIC_PROCESS_ID_LIST = 3
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258


def _configure_extra_apis(kernel32: Any) -> None:
    kernel32.QueryInformationJobObject.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryInformationJobObject.restype = wintypes.BOOL
    kernel32.GetSystemDirectoryW.argtypes = [wintypes.LPWSTR, wintypes.UINT]
    kernel32.GetSystemDirectoryW.restype = wintypes.UINT
    kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL


def _system_directory(kernel32: Any) -> str:
    buffer = ctypes.create_unicode_buffer(32768)
    length = kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not length or length >= len(buffer):
        raise primitive._last_error("GetSystemDirectoryW")
    return buffer.value


def _build_environment_block(
    system_directory: str,
    appcontainer_folder: str,
    keys: tuple[str, ...] | None = None,
) -> tuple[Any, list[str]]:
    temp_directory = os.path.join(appcontainer_folder, "Temp")
    all_values = {
        "LOCALAPPDATA": appcontainer_folder,
        "PATH": system_directory,
        "SYSTEMROOT": os.path.dirname(system_directory),
        "TEMP": temp_directory,
        "TMP": temp_directory,
        "WINDIR": os.path.dirname(system_directory),
    }
    selected_keys = tuple(all_values) if keys is None else keys
    environment_values = {
        key: all_values[key] for key in selected_keys
    }
    # AppContainer launches require the container-specific LOCALAPPDATA
    # location; TEMP and TMP are redirected beneath that profile directory.
    # GetAppContainerFolderPath supplies the authoritative profile path.
    entries = sorted(
        environment_values.items(), key=lambda item: item[0].casefold(),
    )
    environment_text = "\0".join(
        f"{key}={value}" for key, value in entries
    ) + "\0\0"
    environment = ctypes.create_unicode_buffer(len(environment_text))
    for index, character in enumerate(environment_text):
        environment[index] = character
    return environment, [key for key, _ in entries]


def _get_appcontainer_folder_path(userenv: Any, package_sid: str) -> str:
    folder_pointer = ctypes.c_void_p()
    userenv.GetAppContainerFolderPath.argtypes = [
        wintypes.LPCWSTR, ctypes.POINTER(ctypes.c_void_p),
    ]
    userenv.GetAppContainerFolderPath.restype = ctypes.c_long
    hr = userenv.GetAppContainerFolderPath(
        package_sid, ctypes.byref(folder_pointer),
    )
    if hr < 0:
        raise primitive._hresult_error("GetAppContainerFolderPath", hr)
    if not folder_pointer.value:
        raise RuntimeError("GetAppContainerFolderPath returned a null path")
    try:
        return ctypes.wstring_at(folder_pointer.value)
    finally:
        ole32 = ctypes.WinDLL("ole32", use_last_error=True)
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None
        ole32.CoTaskMemFree(folder_pointer)


def _job_process_ids(kernel32: Any, job: wintypes.HANDLE) -> list[int]:
    # JOBOBJECT_BASIC_PROCESS_ID_LIST starts with two DWORD counts followed by
    # ULONG_PTR process IDs. A generous fixed buffer is sufficient for this
    # diagnostic's intentionally small process tree.
    capacity = 64
    pointer_size = ctypes.sizeof(ctypes.c_void_p)
    buffer = ctypes.create_string_buffer(8 + capacity * pointer_size)
    returned = wintypes.DWORD()
    if not kernel32.QueryInformationJobObject(
        job, JOB_OBJECT_BASIC_PROCESS_ID_LIST, buffer,
        ctypes.sizeof(buffer), ctypes.byref(returned),
    ):
        raise primitive._last_error("QueryInformationJobObject(ProcessIdList)")
    assigned = wintypes.DWORD.from_buffer(buffer, 0).value
    available = wintypes.DWORD.from_buffer(buffer, 4).value
    count = min(assigned, available, capacity)
    return [
        int(ctypes.c_size_t.from_buffer(buffer, 8 + index * pointer_size).value)
        for index in range(count)
    ]


def _process_image(kernel32: Any, process_id: int) -> str | None:
    process = kernel32.OpenProcess(0x1000, False, process_id)
    if not process:
        return None
    try:
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not kernel32.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
            return None
        return buffer.value
    finally:
        kernel32.CloseHandle(process)


def _run_one(
    executable: str,
    label: str,
    kernel32: Any,
    userenv: Any,
    advapi32: Any,
    system_directory: str,
    arguments: list[str] | None = None,
    *,
    use_environment: bool = True,
    use_working_directory: bool = True,
    create_no_window: bool = False,
    environment_keys_to_include: tuple[str, ...] | None = None,
    temporary_read_execute_path: str | None = None,
    temporary_read_execute_paths: tuple[str, ...] = (),
    temporary_read_paths: tuple[str, ...] = (),
    temporary_traverse_paths: tuple[str, ...] = (),
) -> dict[str, Any]:
    arguments = ["--version"] if arguments is None else arguments
    result: dict[str, Any] = {
        "harness": label,
        "executable": executable,
        "arguments": arguments,
        "launch_created": False,
        "token_verified": False,
        "exit_code": None,
        "max_job_process_count": 0,
        "errors": [],
    }
    if not os.path.isfile(executable):
        result["errors"].append("Executable path does not exist")
        return result

    profile_name = "FrankHarness-" + uuid.uuid4().hex[:24]
    profile_sid = ctypes.c_void_p()
    job = wintypes.HANDLE()
    process_info = primitive.PROCESS_INFORMATION()
    attribute_list = None
    attribute_initialized = False
    profile_created = False
    process_created = False
    temporary_acl_targets: list[str] = []
    temporary_read_targets: list[str] = []
    temporary_traverse_grants: list[str] = []

    try:
        hr = userenv.CreateAppContainerProfile(
            profile_name, f"Frankenstein {label} compatibility probe",
            "Temporary zero-capability harness diagnostic",
            None, 0, ctypes.byref(profile_sid),
        )
        if hr < 0:
            raise primitive._hresult_error("CreateAppContainerProfile", hr)
        profile_created = True
        expected_sid = primitive._sid_to_text(
            advapi32, kernel32, profile_sid.value,
        )
        result["package_sid"] = expected_sid

        # Optional diagnostic only: grant this fresh package SID read/execute
        # access to one explicitly selected installation tree. The grant is
        # removed in finally, before the disposable profile is deleted.
        # Never use this option in the production launcher.
        read_execute_targets = list(temporary_read_execute_paths)
        if temporary_read_execute_path is not None:
            read_execute_targets.insert(0, temporary_read_execute_path)
        read_execute_targets = list(dict.fromkeys(
            os.path.abspath(path) for path in read_execute_targets
        ))
        for target in read_execute_targets:
            if not os.path.isdir(target):
                raise RuntimeError(
                    "Temporary ACL target must be an existing directory: " + target
                )
            # Record before invoking icacls so cleanup also attempts removal
            # if the command times out after partially applying the grant.
            temporary_acl_targets.append(target)
            grant = subprocess.run(
                [
                    "icacls", target, "/grant",
                    f"*{expected_sid}:(OI)(CI)(RX)",
                ], capture_output=True, text=True, check=False,
                timeout=10,
            )
            if grant.returncode != 0:
                raise RuntimeError(
                    "Temporary package-SID ACL grant failed for "
                    + target + ": "
                    + (grant.stderr.strip() or grant.stdout.strip())
                )
        if read_execute_targets:
            result["temporary_read_execute_paths"] = read_execute_targets
            result["temporary_acl_granted"] = True

        # Optional diagnostic: grant read access to explicitly named files
        # only. Unlike directory RX grants, this cannot inherit to a tree.
        for file_path in temporary_read_paths:
            target = os.path.abspath(file_path)
            if not os.path.isfile(target):
                raise RuntimeError(
                    "Temporary ACL file target must exist: " + target
                )
            temporary_read_targets.append(target)
            grant = subprocess.run(
                [
                    "icacls", target, "/grant",
                    f"*{expected_sid}:(R)",
                ], capture_output=True, text=True, check=False,
                timeout=10,
            )
            if grant.returncode != 0:
                raise RuntimeError(
                    "Temporary package-SID file ACL grant failed for "
                    + target + ": "
                    + (grant.stderr.strip() or grant.stdout.strip())
                )
        if temporary_read_targets:
            result["temporary_read_paths"] = temporary_read_targets
            result["temporary_read_acl_granted"] = True

        # Optional diagnostic: grant non-inheriting RX on ancestor directories
        # so the package can traverse the path to the runtime. No child ACLs
        # are changed by these grants.
        for traverse_path in temporary_traverse_paths:
            target = os.path.abspath(traverse_path)
            if not os.path.isdir(target):
                raise RuntimeError(
                    "Temporary traversal ACL target must be an existing directory"
                )
            temporary_traverse_grants.append(target)
            grant = subprocess.run(
                [
                    "icacls", target, "/grant",
                    f"*{expected_sid}:(X)",
                ], capture_output=True, text=True, check=False,
                timeout=10,
            )
            if grant.returncode != 0:
                raise RuntimeError(
                    "Temporary traversal ACL grant failed for "
                    + target + ": "
                    + (grant.stderr.strip() or grant.stdout.strip())
                )
        if temporary_traverse_grants:
            result["temporary_traverse_paths"] = temporary_traverse_grants
            result["temporary_traverse_acl_granted"] = True

        required = ctypes.c_size_t()
        kernel32.InitializeProcThreadAttributeList(
            None, 1, 0, ctypes.byref(required),
        )
        if not required.value:
            raise primitive._last_error("InitializeProcThreadAttributeList(size)")
        attribute_list = ctypes.create_string_buffer(required.value)
        if not kernel32.InitializeProcThreadAttributeList(
            attribute_list, 1, 0, ctypes.byref(required),
        ):
            raise primitive._last_error("InitializeProcThreadAttributeList")
        attribute_initialized = True

        security = primitive.SECURITY_CAPABILITIES(
            AppContainerSid=profile_sid.value,
            Capabilities=None,
            CapabilityCount=0,
            Reserved=0,
        )
        if not kernel32.UpdateProcThreadAttribute(
            attribute_list, 0, PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES,
            ctypes.byref(security), ctypes.sizeof(security), None, None,
        ):
            raise primitive._last_error("UpdateProcThreadAttribute(SecurityCapabilities)")
        result["zero_capabilities"] = True

        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            raise primitive._last_error("CreateJobObjectW")
        limits = primitive.JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        limits.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel32.SetInformationJobObject(
            job, JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits), ctypes.sizeof(limits),
        ):
            raise primitive._last_error("SetInformationJobObject")
        result["kill_on_job_close"] = True
        result["breakaway_not_enabled"] = True

        # Deliberately do not copy the worker's environment. In particular,
        # USERPROFILE, APPDATA, provider variables, tokens, and API keys are
        # absent. AppContainer-specific LOCALAPPDATA/TEMP/TMP values come
        # from the OS-owned profile folder, not from the worker environment.
        if use_environment:
            appcontainer_folder = _get_appcontainer_folder_path(
                userenv, expected_sid,
            )
            result["appcontainer_folder"] = appcontainer_folder
            environment, environment_keys = _build_environment_block(
                system_directory, appcontainer_folder,
                environment_keys_to_include,
            )
            environment_pointer = ctypes.cast(environment, ctypes.c_void_p)
        else:
            environment_pointer = None
            environment_keys = []
        result["environment_keys"] = environment_keys
        result["uses_explicit_environment"] = use_environment
        result["uses_explicit_working_directory"] = use_working_directory

        command_line = ctypes.create_unicode_buffer(
            subprocess.list2cmdline([executable, *arguments]),
        )
        startup = primitive.STARTUPINFOEXW()
        startup.StartupInfo.cb = ctypes.sizeof(primitive.STARTUPINFOEXW)
        startup.lpAttributeList = ctypes.cast(attribute_list, ctypes.c_void_p)
        flags = CREATE_SUSPENDED | EXTENDED_STARTUPINFO_PRESENT
        if use_environment:
            flags |= CREATE_UNICODE_ENVIRONMENT
        if create_no_window:
            flags |= CREATE_NO_WINDOW
        working_directory = system_directory if use_working_directory else None
        if not kernel32.CreateProcessW(
            executable, command_line, None, None, False, flags,
            environment_pointer, working_directory,
            ctypes.cast(
                ctypes.byref(startup),
                ctypes.POINTER(primitive.STARTUPINFOW),
            ),
            ctypes.byref(process_info),
        ):
            raise primitive._last_error("CreateProcessW(AppContainer harness)")
        process_created = True
        result["launch_created"] = True
        result["pid"] = int(process_info.dwProcessId)

        if not kernel32.AssignProcessToJobObject(job, process_info.hProcess):
            raise primitive._last_error("AssignProcessToJobObject")
        result["assigned_to_job_before_resume"] = True

        in_job = wintypes.BOOL()
        if not kernel32.IsProcessInJob(
            process_info.hProcess, job, ctypes.byref(in_job),
        ):
            raise primitive._last_error("IsProcessInJob")
        result["process_in_expected_job"] = bool(in_job.value)
        if not in_job.value:
            raise RuntimeError("Harness process is not in the expected Job Object")

        is_container, actual_sid = primitive._read_appcontainer_identity(
            kernel32, advapi32, process_info.hProcess,
        )
        result["token_is_appcontainer"] = is_container
        result["actual_package_sid"] = actual_sid
        result["token_verified"] = is_container and actual_sid == expected_sid
        if not result["token_verified"]:
            raise RuntimeError("Harness token does not match the requested AppContainer")

        resumed = kernel32.ResumeThread(process_info.hThread)
        if resumed == 0xFFFFFFFF:
            raise primitive._last_error("ResumeThread")
        if resumed != 1:
            raise RuntimeError(f"Unexpected prior suspend count: {resumed}")
        result["resumed"] = True

        observed: dict[int, str | None] = {}
        deadline_ms = 30_000
        elapsed_ms = 0
        while elapsed_ms <= deadline_ms:
            try:
                ids = _job_process_ids(kernel32, job)
                for process_id in ids:
                    observed.setdefault(process_id, _process_image(kernel32, process_id))
                result["max_job_process_count"] = max(
                    result["max_job_process_count"], len(ids),
                )
            except Exception as exc:
                result["errors"].append(f"Job process inspection: {type(exc).__name__}: {exc}")
                break

            wait = kernel32.WaitForSingleObject(process_info.hProcess, 100)
            if wait == WAIT_OBJECT_0:
                break
            if wait != WAIT_TIMEOUT:
                raise primitive._last_error("WaitForSingleObject")
            elapsed_ms += 100
        else:
            result["timed_out"] = True
            kernel32.TerminateJobObject(job, 124)
            kernel32.WaitForSingleObject(process_info.hProcess, 5_000)

        result["observed_job_processes"] = [
            {"pid": process_id, "image": observed[process_id]}
            for process_id in sorted(observed)
        ]
        result["observed_job_process_count"] = len(observed)
        wait = kernel32.WaitForSingleObject(process_info.hProcess, 0)
        result["process_exited"] = wait == WAIT_OBJECT_0
        if result["process_exited"]:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(
                process_info.hProcess, ctypes.byref(exit_code),
            ):
                raise primitive._last_error("GetExitCodeProcess")
            result["exit_code"] = int(exit_code.value)
        elif not result.get("timed_out"):
            result["errors"].append("Process did not reach a completed state")

    except Exception as exc:
        result["errors"].append(f"{type(exc).__name__}: {exc}")
    finally:
        if process_created and process_info.hProcess:
            if kernel32.WaitForSingleObject(process_info.hProcess, 0) == WAIT_TIMEOUT:
                kernel32.TerminateProcess(process_info.hProcess, 1)
                kernel32.WaitForSingleObject(process_info.hProcess, 5_000)
        acl_removals_ok = True
        for target in reversed(temporary_acl_targets):
            try:
                revoke = subprocess.run(
                    [
                        "icacls", target, "/remove:g",
                        f"*{result.get('package_sid', '')}",
                    ], capture_output=True, text=True, check=False,
                    timeout=10,
                )
                if revoke.returncode != 0:
                    acl_removals_ok = False
                    result["errors"].append(
                        "Temporary package-SID ACL removal failed for "
                        + target + ": "
                        + (revoke.stderr.strip() or revoke.stdout.strip())
                    )
            except subprocess.TimeoutExpired:
                acl_removals_ok = False
                result["errors"].append(
                    "Temporary package-SID ACL removal timed out for " + target
                )
        if temporary_acl_targets:
            result["temporary_acl_removed"] = acl_removals_ok
        read_removals_ok = True
        for target in reversed(temporary_read_targets):
            try:
                revoke = subprocess.run(
                    [
                        "icacls", target, "/remove:g",
                        f"*{result.get('package_sid', '')}",
                    ], capture_output=True, text=True, check=False,
                    timeout=10,
                )
                if revoke.returncode != 0:
                    read_removals_ok = False
                    result["errors"].append(
                        "Temporary file ACL removal failed for "
                        + target + ": "
                        + (revoke.stderr.strip() or revoke.stdout.strip())
                    )
            except subprocess.TimeoutExpired:
                read_removals_ok = False
                result["errors"].append(
                    "Temporary file ACL removal timed out for " + target
                )
        if temporary_read_targets:
            result["temporary_read_acl_removed"] = read_removals_ok
        traversal_removals_ok = True
        for target in reversed(temporary_traverse_grants):
            try:
                revoke = subprocess.run(
                    [
                        "icacls", target, "/remove:g",
                        f"*{result.get('package_sid', '')}",
                    ], capture_output=True, text=True, check=False,
                    timeout=10,
                )
                if revoke.returncode != 0:
                    traversal_removals_ok = False
                    result["errors"].append(
                        "Temporary traversal ACL removal failed for "
                        + target + ": "
                        + (revoke.stderr.strip() or revoke.stdout.strip())
                    )
            except subprocess.TimeoutExpired:
                traversal_removals_ok = False
                result["errors"].append(
                    "Temporary traversal ACL removal timed out for " + target
                )
        if temporary_traverse_grants:
            result["temporary_traverse_acl_removed"] = traversal_removals_ok
        if process_info.hThread:
            kernel32.CloseHandle(process_info.hThread)
        if process_info.hProcess:
            kernel32.CloseHandle(process_info.hProcess)
        if job:
            kernel32.CloseHandle(job)
        if attribute_initialized:
            kernel32.DeleteProcThreadAttributeList(attribute_list)
        if profile_created:
            hr = userenv.DeleteAppContainerProfile(profile_name)
            result["profile_deleted"] = hr >= 0
            if hr < 0:
                result["errors"].append(
                    f"DeleteAppContainerProfile failed with HRESULT 0x{hr & 0xFFFFFFFF:08X}"
                )
        if profile_sid.value:
            advapi32.FreeSid.argtypes = [ctypes.c_void_p]
            advapi32.FreeSid.restype = ctypes.c_void_p
            advapi32.FreeSid(profile_sid)

    result["passed"] = (
        not result["errors"]
        and result.get("launch_created") is True
        and result.get("assigned_to_job_before_resume") is True
        and result.get("token_verified") is True
        and result.get("process_exited") is True
        and result.get("exit_code") == 0
        and result.get("profile_deleted") is True
        and not result.get("timed_out", False)
    )
    return result


def run_probe() -> dict[str, Any]:
    if os.name != "nt":
        raise RuntimeError("This probe is supported only on Windows")
    kernel32, userenv, advapi32 = primitive._configure_signatures()
    _configure_extra_apis(kernel32)
    system_directory = _system_directory(kernel32)
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("LOCALAPPDATA is unavailable to the diagnostic parent")

    # Use a Windows-owned executable as a control. It receives the same
    # explicit environment block, working directory, AppContainer token, and
    # Job Object policy as the harnesses. A successful control launch isolates
    # a subsequent failure to the harness executable/runtime rather than the
    # shared CreateProcessW/environment setup.
    system_executable = os.path.join(system_directory, "whoami.exe")
    # Reproduce the passing primitive inputs first, then isolate the
    # explicit environment block by testing empty, one-entry, and full forms
    # with a null working directory. Add the explicit working directory only
    # in the final control. Harnesses run only if that final control passes.
    control_baseline = _run_one(
        system_executable, "windows_control_baseline", kernel32, userenv,
        advapi32, system_directory, arguments=[], use_environment=False,
        use_working_directory=False, create_no_window=True,
    )
    control_environment = _run_one(
        system_executable, "windows_control_appcontainer_environment",
        kernel32, userenv, advapi32, system_directory, arguments=[],
        use_environment=True,
        use_working_directory=False, create_no_window=True,
    )
    control = _run_one(
        system_executable, "windows_control_full", kernel32, userenv,
        advapi32, system_directory, arguments=[],
    )
    targets = [
        (
            "hermes",
            os.path.join(local_app_data, "hermes", "bin", "hermes.exe"),
        ),
        (
            "omp",
            os.path.join(local_app_data, "omp", "omp.exe"),
        ),
    ]
    results = (
        [
            _run_one(path, label, kernel32, userenv, advapi32, system_directory)
            for label, path in targets
        ]
        if control["passed"] else []
    )
    return {
        "probe": "windows_harness_appcontainer_compatibility",
        "control_baseline": control_baseline,
        "control_environment": control_environment,
        "control": control,
        "results": results,
        "passed": (
            control_baseline["passed"]
            and control_environment["passed"]
            and control["passed"]
            and all(item["passed"] for item in results)
        ),
        "scope": (
            "Version-command launch diagnostic only. Uses fresh zero-capability "
            "AppContainers, minimal explicit environment, suspended launch, and "
            "kill-on-close Job Objects. Records launch/token/exit and sampled Job "
            "process IDs and sampled image paths. Does not grant filesystem access, "
            "or capture stdout/stderr, "
            "test model networking, configuration, MCP/tools, normal tasks, "
            "production broker IPC, or managed credential delivery."
        ),
    }


def main() -> int:
    if os.name != "nt":
        print(json.dumps({
            "probe": "windows_harness_appcontainer_compatibility",
            "passed": False,
            "errors": ["This probe is supported only on Windows"],
        }, indent=2))
        return 2
    result = run_probe()
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
