from __future__ import annotations

import ctypes
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.environment import postgresql_process as postgresql_process_module
from core.environment.postgresql_process import (
    PostgreSQLProcessError,
    PostgreSQLProcessManager,
    PostgreSQLProcessStatus,
)


def _manager(tmp_path: Path) -> PostgreSQLProcessManager:
    manager = object.__new__(PostgreSQLProcessManager)
    manager.installation_root = tmp_path / "runtime"
    manager.data_path = tmp_path / "data"
    manager.log_path = tmp_path / "postgresql.log"
    manager.host = "127.0.0.1"
    manager.port = 5432
    manager.startup_timeout = 5
    manager.pg_ctl = manager.installation_root / "bin" / "pg_ctl.exe"
    manager.pg_isready = manager.installation_root / "bin" / "pg_isready.exe"
    manager.data_path.mkdir()
    return manager


def _pid_file(manager: PostgreSQLProcessManager, *, pid: int = 7284) -> Path:
    path = manager.data_path / "postmaster.pid"
    path.write_text(
        f"{pid}\n{manager.data_path}\n1798314773\n{manager.port}\n\n127.0.0.1\nready\n",
        encoding="ascii",
    )
    return path


def test_stale_pid_is_removed_only_after_pid_absence_and_port_availability(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    pid_file = _pid_file(manager)
    monkeypatch.setattr(manager, "_pid_process_is_alive", lambda _pid: False)
    monkeypatch.setattr(manager, "_port_is_available", lambda: True)

    assert manager._remove_verified_stale_pid_file() is True
    assert not pid_file.exists()


@pytest.mark.parametrize(
    ("pid_alive", "port_available"),
    [(True, True), (False, False)],
)
def test_stale_pid_recovery_refuses_live_pid_or_occupied_port(
    tmp_path, monkeypatch, pid_alive, port_available
):
    manager = _manager(tmp_path)
    pid_file = _pid_file(manager)
    monkeypatch.setattr(
        manager, "_pid_process_is_alive", lambda _pid: pid_alive
    )
    monkeypatch.setattr(
        manager, "_port_is_available", lambda: port_available
    )

    with pytest.raises(PostgreSQLProcessError):
        manager._remove_verified_stale_pid_file()

    assert pid_file.exists()


def test_stale_pid_recovery_refuses_out_of_range_windows_pid(tmp_path):
    manager = _manager(tmp_path)
    pid_file = _pid_file(manager, pid=0x100000000)

    with pytest.raises(PostgreSQLProcessError, match="does not identify"):
        manager._remove_verified_stale_pid_file()

    assert pid_file.exists()


def test_stale_pid_recovery_refuses_pid_file_for_another_data_directory(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    pid_file = _pid_file(manager)
    pid_file.write_text(
        f"7284\n{tmp_path / 'other-data'}\n1798314773\n5432\n",
        encoding="ascii",
    )
    monkeypatch.setattr(manager, "_pid_process_is_alive", lambda _pid: False)
    monkeypatch.setattr(manager, "_port_is_available", lambda: True)

    with pytest.raises(PostgreSQLProcessError, match="does not identify"):
        manager._remove_verified_stale_pid_file()

    assert pid_file.exists()


def test_start_recovers_verified_stale_pid_then_starts_managed_cluster(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    pid_file = _pid_file(manager)
    states = iter(
        (
            PostgreSQLProcessStatus(False, False, 7284, "stale PID"),
            PostgreSQLProcessStatus(True, True, 9000, "ready"),
        )
    )
    commands = []
    monkeypatch.setattr(manager, "_validate_cluster", lambda: None)
    monkeypatch.setattr(manager, "status", lambda: next(states))
    monkeypatch.setattr(manager, "_pid_process_is_alive", lambda _pid: False)
    monkeypatch.setattr(manager, "_port_is_available", lambda: True)

    def run(arguments, timeout=15):
        commands.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, "", "")

    monkeypatch.setattr(manager, "_run", run)
    monkeypatch.setattr(manager, "_ready", lambda: True)

    result = manager.start()

    assert result.ready is True
    assert not pid_file.exists()
    assert any(arguments[-1] == "start" for arguments in commands)


def test_unverifiable_pid_process_state_is_not_treated_as_stale(
    tmp_path, monkeypatch
):
    manager = _manager(tmp_path)
    pid_file = _pid_file(manager)

    def ambiguous(_pid):
        raise PostgreSQLProcessError("Cannot safely determine PID state.")

    monkeypatch.setattr(manager, "_pid_process_is_alive", ambiguous)
    monkeypatch.setattr(manager, "_port_is_available", lambda: True)

    with pytest.raises(PostgreSQLProcessError, match="Cannot safely determine"):
        manager._remove_verified_stale_pid_file()

    assert pid_file.exists()


def test_windows_pid_probe_uses_query_api_and_never_os_kill(monkeypatch):
    calls = []

    class FakeFunction:
        def __init__(self, callback):
            self.callback = callback

        def __call__(self, *args):
            return self.callback(*args)

    class FakeKernel32:
        def __init__(self):
            self.OpenProcess = FakeFunction(
                lambda access, inherit, pid: (
                    calls.append(("open", access, inherit, pid)) or 123
                )
            )

            def query(handle, output):
                calls.append(("query", handle))
                output._obj.value = 259
                return 1

            self.GetExitCodeProcess = FakeFunction(query)
            self.CloseHandle = FakeFunction(
                lambda handle: calls.append(("close", handle)) or 1
            )

    kernel32 = FakeKernel32()
    monkeypatch.setattr(
        postgresql_process_module.ctypes,
        "WinDLL",
        lambda *_args, **_kwargs: kernel32,
        raising=False,
    )
    monkeypatch.setattr(
        postgresql_process_module.ctypes,
        "get_last_error",
        lambda: 0,
        raising=False,
    )
    monkeypatch.setattr(
        postgresql_process_module.os,
        "kill",
        lambda *_args: pytest.fail("os.kill must never be used for Windows PID checks"),
    )

    assert PostgreSQLProcessManager._pid_process_is_alive(7284) is True
    assert [call[0] for call in calls] == ["open", "query", "close"]


def test_windows_pid_probe_treats_only_invalid_parameter_as_missing(monkeypatch):
    class FakeFunction:
        def __call__(self, *_args):
            return 0

    class FakeKernel32:
        def __init__(self):
            self.OpenProcess = FakeFunction()
            self.GetExitCodeProcess = FakeFunction()
            self.CloseHandle = FakeFunction()

    monkeypatch.setattr(
        postgresql_process_module.ctypes,
        "WinDLL",
        lambda *_args, **_kwargs: FakeKernel32(),
        raising=False,
    )
    monkeypatch.setattr(
        postgresql_process_module.ctypes,
        "get_last_error",
        lambda: 87,
        raising=False,
    )

    assert PostgreSQLProcessManager._pid_process_is_alive(7284) is False


def test_windows_pid_probe_fails_closed_on_access_denied(monkeypatch):
    class FakeFunction:
        def __call__(self, *_args):
            return 0

    class FakeKernel32:
        def __init__(self):
            self.OpenProcess = FakeFunction()
            self.GetExitCodeProcess = FakeFunction()
            self.CloseHandle = FakeFunction()

    monkeypatch.setattr(
        postgresql_process_module.ctypes,
        "WinDLL",
        lambda *_args, **_kwargs: FakeKernel32(),
        raising=False,
    )
    monkeypatch.setattr(
        postgresql_process_module.ctypes,
        "get_last_error",
        lambda: 5,
        raising=False,
    )

    with pytest.raises(PostgreSQLProcessError, match="Windows error 5"):
        PostgreSQLProcessManager._pid_process_is_alive(7284)
