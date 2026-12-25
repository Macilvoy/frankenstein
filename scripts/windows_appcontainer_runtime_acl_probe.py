from __future__ import annotations

"""Compare Hermes launcher and direct Python entry-point execution in AppContainer.

Run from the repository root:
    .\\.venv\\Scripts\\python.exe scripts\\windows_appcontainer_runtime_acl_probe.py

Temporary grants are restricted to the runtime directory, exact Hermes entry-point
file, and non-inheriting traversal on its two containing directories. All grants
are removed during cleanup. This diagnostic does not change production policy.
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

    # Bypass the Windows launcher. Grant the runtime directory RX, read on
    # the one entry-point file, and traversal-only access on its two parents.
    # No inheritable ACL is applied to the Hermes source tree.
    direct_entrypoint_result = harness_probe._run_one(
        executable,
        "hermes_python_entrypoint_direct",
        kernel32,
        userenv,
        advapi32,
        system_directory,
        arguments=["-I", hermes_entrypoint, "--version"],
        temporary_read_execute_path=runtime,
        temporary_read_paths=(hermes_entrypoint,),
        temporary_traverse_paths=(hermes_root, hermes_agent),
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
            and direct_entrypoint_result.get("temporary_read_acl_removed") is True
            and direct_entrypoint_result.get("temporary_traverse_acl_removed") is True
            and direct_entrypoint_result.get("passed") is True
            and hermes_result.get("passed") is True
            and hermes_result.get("temporary_acl_removed") is True
            and hermes_result.get("temporary_traverse_acl_removed", True) is True
        ),
        "scope": (
            "Diagnostic only. Each run uses a fresh zero-capability AppContainer "
            "and kill-on-close Job Object. Grants read/execute to the bundled "
            "runtime, read to the single Hermes entry-point file, and traversal "
            "only on its two containing directories; all grants are removed. "
            "No inheritable ACL is applied. Does not grant "
            "project files, network, MCP/tools, or credentials."
        ),
    }
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
