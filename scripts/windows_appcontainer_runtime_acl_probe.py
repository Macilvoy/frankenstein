from __future__ import annotations

"""Test bundled Hermes Python under AppContainer with a temporary, scoped ACL grant.

Run from the repository root:
    .\\.venv\\Scripts\\python.exe scripts\\windows_appcontainer_runtime_acl_probe.py

The grant is limited to the exact temporary AppContainer package SID and the
Hermes bundled Python runtime directory. It is removed in the probe's cleanup.
This is a diagnostic only; it does not change the normal harness probe.
"""

import json
import os

import windows_appcontainer_probe as primitive
import windows_harness_appcontainer_probe as harness_probe


def main() -> int:
    if os.name != "nt":
        raise RuntimeError("This probe is supported only on Windows")

    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        raise RuntimeError("LOCALAPPDATA is unavailable")

    runtime = os.path.join(
        local_app_data,
        "hermes",
        "tools",
        "python-3.14.9+20261021-win32-x64",
    )
    executable = os.path.join(runtime, "python.exe")
    if not os.path.isfile(executable):
        raise RuntimeError(f"Hermes bundled Python was not found: {executable}")

    kernel32, userenv, advapi32 = primitive._configure_signatures()
    harness_probe._configure_extra_apis(kernel32)
    system_directory = harness_probe._system_directory(kernel32)

    python_result = harness_probe._run_one(
        executable,
        "hermes_bundled_python_with_temporary_runtime_acl",
        kernel32,
        userenv,
        advapi32,
        system_directory,
        arguments=[
            "-I", "-c",
            "import subprocess,sys; print(sys.executable); print(sys.version); "
            "child=subprocess.run([sys.executable, '-I', '-c', "
            "'print(\\\"AppContainer child process passed\\\")'], check=False); "
            "print('CHILD_EXIT_CODE=' + str(child.returncode)); "
            "raise SystemExit(child.returncode)",
        ],
        temporary_read_execute_path=runtime,
    )

    hermes_root = os.path.join(local_app_data, "hermes")
    hermes_agent = os.path.join(hermes_root, "hermes-agent")
    hermes_entrypoint = os.path.join(hermes_agent, "hermes")
    if not os.path.isfile(hermes_entrypoint):
        raise RuntimeError(f"Hermes Python entry point was not found: {hermes_entrypoint}")

    # Bypass the Windows distlib launcher and invoke its embedded entry point
    # directly with the bundled interpreter. Grant only the runtime and source
    # checkout directories to this fresh SID; cleanup removes both grants.
    direct_entrypoint_result = harness_probe._run_one(
        executable,
        "hermes_python_entrypoint_direct",
        kernel32,
        userenv,
        advapi32,
        system_directory,
        arguments=["-I", hermes_entrypoint, "--version"],
        temporary_read_execute_paths=(runtime, hermes_agent),
    )

    hermes_launcher = os.path.join(
        local_app_data, "hermes", "bin", "hermes.exe",
    )
    hermes_result = harness_probe._run_one(
        hermes_launcher,
        "hermes_version_with_temporary_runtime_acl",
        kernel32,
        userenv,
        advapi32,
        system_directory,
        arguments=["--version"],
        temporary_read_execute_path=runtime,
    )

    result = {
        "probe": "windows_appcontainer_runtime_acl",
        "python_runtime_and_child_process": python_result,
        "hermes_direct_entrypoint": direct_entrypoint_result,
        "hermes_launcher": hermes_result,
        "passed": (
            python_result.get("passed") is True
            and python_result.get("temporary_acl_removed") is True
            and direct_entrypoint_result.get("temporary_acl_removed") is True
            and direct_entrypoint_result.get("passed") is True
            and hermes_result.get("passed") is True
            and hermes_result.get("temporary_acl_removed") is True
            and hermes_result.get("temporary_traverse_acl_removed") is True
        ),
        "scope": (
            "Diagnostic only. Each run uses a fresh zero-capability AppContainer "
            "and kill-on-close Job Object. Grants read/execute only to the exact "
            "temporary package SID on the bundled runtime and, for the direct "
            "entry-point test only, the Hermes CLI source directory; all grants "
            "are removed. Does not grant "
            "project files, network, MCP/tools, or credentials."
        ),
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
