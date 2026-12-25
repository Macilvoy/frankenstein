from __future__ import annotations

import threading
import time

import pytest

from integrations.windows_supervisor_runtime import (
    WindowsSupervisorExecutionRuntime,
    WindowsSupervisorRuntimeError,
)


class FakeChild:
    def __init__(self, exit_after=2):
        self.polls = 0
        self.exit_after = exit_after
        self.cancelled = False

    def poll_exit_code(self):
        self.polls += 1
        return 0 if self.polls >= self.exit_after else None

    def cancel(self):
        self.cancelled = True


class FakePump:
    def __init__(self, error=None):
        self.started = False
        self.waited = False
        self.error = error

    def start(self):
        self.started = True

    def wait(self, timeout=None):
        self.waited = True
        if self.error:
            raise self.error


class FakeControl:
    def __init__(self, *, delay=0, error=None):
        self.delay = delay
        self.error = error
        self.called = False

    def serve(self):
        self.called = True
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise self.error


def test_runtime_starts_capture_and_services_control_until_ack():
    child, pump = FakeChild(), FakePump()
    control = FakeControl(delay=0.03)
    runtime = WindowsSupervisorExecutionRuntime(
        child=child, output_pump=pump, control_plane=control, poll_interval=0.001
    )
    assert runtime.run() == 0
    assert pump.started and pump.waited and control.called


def test_runtime_cancels_child_when_control_channel_fails():
    child, pump = FakeChild(exit_after=100), FakePump()
    control = FakeControl(error=RuntimeError("pipe failed"))
    runtime = WindowsSupervisorExecutionRuntime(
        child=child, output_pump=pump, control_plane=control, poll_interval=0.001
    )
    with pytest.raises(WindowsSupervisorRuntimeError, match="control channel failed"):
        runtime.run()
    assert child.cancelled


def test_runtime_fails_closed_when_output_capture_cannot_finalize():
    child, pump = FakeChild(), FakePump(error=RuntimeError("capture failed"))
    control = FakeControl()
    runtime = WindowsSupervisorExecutionRuntime(
        child=child, output_pump=pump, control_plane=control, poll_interval=0.001
    )
    with pytest.raises(WindowsSupervisorRuntimeError, match="Output capture"):
        runtime.run()
    assert child.cancelled


def test_runtime_is_single_use():
    runtime = WindowsSupervisorExecutionRuntime(
        child=FakeChild(), output_pump=FakePump(), control_plane=FakeControl()
    )
    runtime.run()
    with pytest.raises(WindowsSupervisorRuntimeError, match="only run once"):
        runtime.run()


def test_runtime_rejects_invalid_poll_interval():
    with pytest.raises(ValueError):
        WindowsSupervisorExecutionRuntime(
            child=FakeChild(), output_pump=FakePump(), control_plane=FakeControl(),
            poll_interval=0,
        )


def test_runtime_runs_start_barrier_only_after_capture_and_control_are_started():
    events = []

    class OrderedPump(FakePump):
        def start(self):
            super().start()
            events.append("capture")

    class OrderedControl(FakeControl):
        def serve(self):
            events.append("control")
            super().serve()

    child = FakeChild()
    runtime = WindowsSupervisorExecutionRuntime(
        child=child,
        output_pump=OrderedPump(),
        control_plane=OrderedControl(delay=0.02),
        poll_interval=0.001,
        on_started=lambda: events.append("resume-and-journal-running"),
    )
    assert runtime.run() == 0
    assert events.index("capture") < events.index("resume-and-journal-running")
    assert "control" in events


def test_runtime_cancels_child_when_durable_start_barrier_fails():
    child = FakeChild(exit_after=100)
    runtime = WindowsSupervisorExecutionRuntime(
        child=child,
        output_pump=FakePump(),
        control_plane=FakeControl(),
        poll_interval=0.001,
        on_started=lambda: (_ for _ in ()).throw(OSError("journal running write failed")),
    )
    with pytest.raises(WindowsSupervisorRuntimeError, match="durable start barrier"):
        runtime.run()
    assert child.cancelled


def test_runtime_waits_for_named_pipe_listener_before_readiness_and_resume():
    events = []

    class ListeningControl(FakeControl):
        def wait_until_listening(self, timeout=10.0):
            events.append("pipe-listening")

        def serve(self):
            events.append("control-serve")
            super().serve()

    runtime = WindowsSupervisorExecutionRuntime(
        child=FakeChild(),
        output_pump=FakePump(),
        control_plane=ListeningControl(delay=0.01),
        poll_interval=0.001,
        on_ready=lambda: events.append("ready"),
        on_started=lambda: events.append("resume"),
    )
    assert runtime.run() == 0
    assert events.index("control-serve") < events.index("pipe-listening")
    assert events.index("pipe-listening") < events.index("ready")
    assert events.index("ready") < events.index("resume")


def test_runtime_cancels_child_when_pipe_listener_never_becomes_ready():
    child = FakeChild(exit_after=100)
    control = FakeControl()
    control.wait_until_listening = lambda timeout=10.0: (_ for _ in ()).throw(
        TimeoutError("pipe listener timeout")
    )
    runtime = WindowsSupervisorExecutionRuntime(
        child=child,
        output_pump=FakePump(),
        control_plane=control,
        poll_interval=0.001,
        on_ready=lambda: pytest.fail("readiness must not be published"),
    )
    with pytest.raises(WindowsSupervisorRuntimeError, match="named-pipe endpoint"):
        runtime.run()
    assert child.cancelled
