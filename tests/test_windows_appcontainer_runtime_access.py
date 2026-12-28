from __future__ import annotations

from types import SimpleNamespace

import pytest

from integrations.windows_appcontainer_runtime_access import (
    WindowsAppContainerRuntimeAccess,
    WindowsAppContainerRuntimeAccessError,
)


def _touch(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"runtime")


def test_omp_runtime_access_is_scoped_and_revoked(tmp_path):
    install = tmp_path / "omp-install"
    harness = install / "omp.exe"
    python_root = tmp_path / "python"
    python = python_root / "python.exe"
    _touch(harness)
    _touch(python)
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    lease = WindowsAppContainerRuntimeAccess(
        "S-1-15-2-123-456",
        harness_id="omp",
        harness_executable=harness,
        python_executable=python,
        runner=runner,
    )
    lease.open()

    grants = [call for call in calls if "/grant" in call]
    assert len(grants) == 3
    assert any(str(install) in call for call in grants)
    assert any(str(python_root) in call for call in grants)
    assert any(str(harness) in call for call in grants)
    assert all("*S-1-15-2-123-456:" in call[-1] for call in grants)
    assert all(call[1] != str(tmp_path) for call in grants)

    lease.close()
    revocations = [call for call in calls if "/remove:g" in call]
    assert len(revocations) == 3
    assert lease._grants == []


def test_runtime_access_rolls_back_partial_grants(tmp_path):
    install = tmp_path / "omp-install"
    harness = install / "omp.exe"
    python_root = tmp_path / "python"
    python = python_root / "python.exe"
    _touch(harness)
    _touch(python)
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if "/grant" in command and len([item for item in calls if "/grant" in item]) == 2:
            return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)

    lease = WindowsAppContainerRuntimeAccess(
        "S-1-15-2-123-456",
        harness_id="omp",
        harness_executable=harness,
        python_executable=python,
        runner=runner,
    )
    with pytest.raises(WindowsAppContainerRuntimeAccessError):
        lease.open()

    assert any("/remove:g" in call for call in calls)
    assert lease._grants == []


def test_runtime_access_rejects_reparse_harness_path(tmp_path):
    install = tmp_path / "install"
    _touch(install / "omp.exe")
    link = tmp_path / "link.exe"
    try:
        link.symlink_to(install / "omp.exe")
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is unavailable")
    python = tmp_path / "python" / "python.exe"
    _touch(python)

    with pytest.raises(WindowsAppContainerRuntimeAccessError):
        WindowsAppContainerRuntimeAccess(
            "S-1-15-2-123-456",
            harness_id="omp",
            harness_executable=link,
            python_executable=python,
            runner=lambda *_args, **_kwargs: SimpleNamespace(returncode=0),
        )



def test_runtime_access_resolves_redirected_parent_before_acl(tmp_path):
    real_install = tmp_path / "real-install"
    harness = real_install / "omp.exe"
    python_root = tmp_path / "python"
    python = python_root / "python.exe"
    _touch(harness)
    _touch(python)
    redirected = tmp_path / "redirected-install"
    try:
        redirected.symlink_to(real_install, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("directory symlink creation is unavailable")
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0)

    lease = WindowsAppContainerRuntimeAccess(
        "S-1-15-2-123-456",
        harness_id="omp",
        harness_executable=redirected / "omp.exe",
        python_executable=python,
        runner=runner,
    )
    lease.open()
    assert any(str(real_install) in call for call in calls if "/grant" in call)
    assert not any(str(redirected) in call for call in calls)
    lease.close()


def test_runtime_access_preserves_grant_and_rollback_reasons_safely(tmp_path):
    install = tmp_path / "omp-install"
    harness = install / "omp.exe"
    python_root = tmp_path / "python"
    python = python_root / "python.exe"
    _touch(harness)
    _touch(python)
    calls = []

    def runner(command, **kwargs):
        calls.append(command)
        if "/grant" in command:
            return SimpleNamespace(
                returncode=1,
                stderr="Access is denied: C:\\Users\\private\\runtime",
                stdout="",
            )
        return SimpleNamespace(
            returncode=1,
            stderr="Access is denied: C:\\Users\\private\\runtime",
            stdout="",
        )

    lease = WindowsAppContainerRuntimeAccess(
        "S-1-15-2-123-456",
        harness_id="omp",
        harness_executable=harness,
        python_executable=python,
        runner=runner,
    )
    with pytest.raises(WindowsAppContainerRuntimeAccessError) as exc:
        lease.open()

    message = str(exc.value)
    assert "Runtime ACL grant failed for Python wrapper runtime directory" in message
    assert "partial-grant rollback failed" in message
    assert "revocation failed for Python wrapper runtime directory" in message
    assert "access denied" in message.casefold()
    assert "C:\\Users\\private" not in message
    assert "runtime.exe" not in message


def test_runtime_access_reports_safe_acl_denial(tmp_path):
    install = tmp_path / "omp-install"
    harness = install / "omp.exe"
    python_root = tmp_path / "python"
    python = python_root / "python.exe"
    _touch(harness)
    _touch(python)

    def runner(command, **kwargs):
        if "/grant" in command:
            return SimpleNamespace(
                returncode=1,
                stderr="Access is denied: C:\\Users\\private\\runtime",
                stdout="",
            )
        return SimpleNamespace(returncode=0, stderr="", stdout="")

    lease = WindowsAppContainerRuntimeAccess(
        "S-1-15-2-123-456",
        harness_id="omp",
        harness_executable=harness,
        python_executable=python,
        runner=runner,
    )
    with pytest.raises(WindowsAppContainerRuntimeAccessError) as exc:
        lease.open()
    assert "access denied" in str(exc.value).casefold()
    assert "C:\\Users\\private" not in str(exc.value)
