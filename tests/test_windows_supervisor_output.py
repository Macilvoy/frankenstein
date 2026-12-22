import io
import tempfile
import threading
import time

import pytest

from core.credentials.redaction import SecretRedactor
from integrations.windows_supervisor_capture import RedactedOutputSpool
from integrations.windows_supervisor_output import (
    SupervisorOutputPumpError,
    WindowsSupervisorOutputPump,
)


def make_capture():
    stream = tempfile.TemporaryFile(mode="w+b")
    return stream, RedactedOutputSpool(stream, SecretRedactor())


def test_output_pump_drains_both_streams_and_finishes_capture():
    spool_file, capture = make_capture()
    cancelled = []
    pump = WindowsSupervisorOutputPump(
        (io.BytesIO(b"stdout text"), io.BytesIO(b"stderr text")),
        capture,
        cancel=lambda: cancelled.append(True),
        chunk_bytes=4,
        queue_chunks=2,
    )
    pump.start()
    pump.wait(2)
    assert pump.finished
    assert capture.terminal
    assert not capture.failed
    assert cancelled == []
    batch = capture.read_after(0, max_bytes=1024)
    assert sorted(batch.payload.split(b" ")) == sorted([b"stdout", b"stderr", b"texttext"])
    spool_file.close()


def test_output_pump_applies_bounded_backpressure_configuration():
    _, capture = make_capture()
    pump = WindowsSupervisorOutputPump(
        (io.BytesIO(b"x"),), capture, cancel=lambda: None,
        chunk_bytes=32, queue_chunks=3,
    )
    assert pump.pending_chunk_limit_bytes == 96


def test_output_pump_rejects_duplicate_start_and_wait_before_start():
    _, capture = make_capture()
    pump = WindowsSupervisorOutputPump(
        (io.BytesIO(b""),), capture, cancel=lambda: None
    )
    with pytest.raises(SupervisorOutputPumpError, match="not been started"):
        pump.wait()
    pump.start()
    pump.wait(2)
    with pytest.raises(SupervisorOutputPumpError, match="only be started once"):
        pump.start()


def test_output_pump_aborts_capture_and_cancels_child_on_pipe_read_error():
    class BrokenPipe:
        def read(self, size):
            raise OSError("private pipe detail")

    _, capture = make_capture()
    cancelled = threading.Event()
    pump = WindowsSupervisorOutputPump(
        (BrokenPipe(),), capture, cancel=cancelled.set
    )
    pump.start()
    with pytest.raises(SupervisorOutputPumpError, match="could not be read"):
        pump.wait(2)
    assert capture.failed
    assert cancelled.is_set()


def test_output_pump_aborts_and_cancels_child_when_capture_fails():
    class BrokenCapture:
        terminal = False
        failed = False

        def feed(self, chunk):
            raise OSError("private spool detail")

        def finish(self):
            raise AssertionError("finish must not run")

        def abort(self):
            self.failed = True

    cancelled = threading.Event()
    pump = WindowsSupervisorOutputPump(
        (io.BytesIO(b"secret output"),),
        BrokenCapture(),
        cancel=cancelled.set,
    )
    pump.start()
    with pytest.raises(SupervisorOutputPumpError, match="capture failed"):
        pump.wait(2)
    assert cancelled.is_set()
