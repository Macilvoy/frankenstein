from __future__ import annotations

import subprocess
from unittest.mock import Mock

import pytest

from integrations.windows_supervisor_child import (
    WindowsSupervisorChildError,
    WindowsSupervisorChildProcess,
)


class FakeProcess:
    pid = 1234

    def __init__(self, outcomes=()):
        self.stdout = Mock()
        self.stderr = Mock()
        self.outcomes = list(outcomes)
        self.terminated = 0
        self.killed = 0
        self.wait_calls = []

    def poll(self):
        return self.outcomes[0] if self.outcomes else None

    def terminate(self):
        self.terminated += 1

    def kill(self):
        self.killed += 1
        if not self.outcomes:
            self.outcomes.append(-9)

    def wait(self, timeout=None):
        self.wait_calls.append(timeout)
        if self.outcomes:
            return self.outcomes[0]
        raise subprocess.TimeoutExpired("child", timeout)


def test_child_retains_native_process_object_and_exposes_separate_pipes():
    process = FakeProcess([0])
    child = WindowsSupervisorChildProcess(process)
    assert child.pid == 1234
    assert child.stdout is process.stdout
    assert child.stderr is process.stderr
    assert child.poll_exit_code() == 0


def test_cancel_uses_owned_process_handle_and_is_idempotent_after_exit():
    process = FakeProcess([7])
    child = WindowsSupervisorChildProcess(process)
    assert child.cancel() == 7
    assert process.terminated == 0
    assert process.killed == 0
    assert child.cancelled


def test_cancel_terminates_then_escalates_to_kill_after_timeout():
    process = FakeProcess()
    child = WindowsSupervisorChildProcess(process)
    result = child.cancel(terminate_timeout=0, kill_timeout=1)
    assert result == -9
    assert process.terminated == 1
    assert process.killed == 1


def test_cancel_rejects_invalid_timeouts():
    child = WindowsSupervisorChildProcess(FakeProcess())
    with pytest.raises(ValueError):
        child.cancel(terminate_timeout=-1)


def test_close_streams_closes_both_parent_pipe_handles():
    process = FakeProcess()
    child = WindowsSupervisorChildProcess(process)
    child.close_streams()
    process.stdout.close.assert_called_once_with()
    process.stderr.close.assert_called_once_with()


def test_constructor_requires_both_output_pipes():
    process = FakeProcess()
    process.stderr = None
    with pytest.raises(TypeError, match="pipes"):
        WindowsSupervisorChildProcess(process)
