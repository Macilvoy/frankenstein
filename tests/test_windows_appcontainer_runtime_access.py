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
    assert all(str(tmp_path) not in call for call in grants)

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
